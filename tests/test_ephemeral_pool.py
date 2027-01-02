"""Ephemeral pool management (aegis-za4f.3): resize, pause, drain, per-job
concurrency and the queue TTL. Each check here is also shown saying no."""
from __future__ import annotations

import json
import time

import pytest

from shantytown import cli, config
from shantytown import ephemeral as eph

from test_ephemeral import NOW, _rec, _st, _ticket, store  # noqa: F401


# --- pool size ------------------------------------------------------------------

def test_a_runtime_pool_size_replaces_the_config_cap(store, monkeypatch, capsys):
    root, _panes, launched = store                 # config max_agents = 1
    monkeypatch.setattr(eph, "kick_drain", lambda r: None)
    assert _st(root, "--ephemeral", "--job", "task", "--repo", "o/n", "--item", "it-1") == cli.OK
    # At the config cap the second spawn queues ...
    assert _st(root, "--ephemeral", "--job", "task", "--repo", "o/n", "--item", "it-2") == cli.OK
    assert "QUEUED" in capsys.readouterr().out and len(launched) == 1
    monkeypatch.setattr(cli, "_spawn_item_state", lambda a, i: "open")
    # ... and after a resize to 2 a job launches straight away. It is the one that
    # waited: the third used to take the new slot and pass it.
    assert _st(root, "--pool", "size", "2") == cli.OK
    assert eph.pool_state(root)["size"] == 2
    assert _st(root, "--ephemeral", "--job", "task", "--repo", "o/n", "--item", "it-3") == cli.OK
    assert len(launched) == 1
    assert _st(root, "--drain") == cli.OK
    assert len(launched) == 2 and [t["item"] for t in eph.tickets(root)] == ["it-3"]
    assert _st(root, "--pool", "status") == cli.OK
    out = capsys.readouterr().out
    assert "pool: open; 2/2 slot(s) live (set by boss, config 1); 1 queued" in out
    # `size config` returns to the toml cap.
    assert _st(root, "--pool", "size", "config") == cli.OK
    assert eph.pool_state(root)["size"] is None


@pytest.mark.parametrize("bad", ["0", "-1", "two"])
def test_pool_size_refuses_a_non_positive_size(store, capsys, bad):
    root, _panes, _launched = store
    assert _st(root, "--pool", "size", bad) == cli.REFUSED
    assert "integer >= 1" in capsys.readouterr().err
    assert eph.pool_state(root)["size"] is None


def test_a_runtime_size_cannot_switch_on_a_host_whose_config_is_off(tmp_path):
    policy = config.Ephemeral(max_agents=0)
    assert eph.pooled(policy, {"size": 5}).max_agents == 0


def test_a_corrupt_pool_file_falls_back_to_config_never_wedges(tmp_path):
    eph.pool_path(tmp_path).parent.mkdir(parents=True)
    eph.pool_path(tmp_path).write_text("{not json")
    assert eph.pool_state(tmp_path) == {"size": None, "paused": False, "draining": False}


def test_a_worker_cannot_change_the_pool_but_can_read_it(store, monkeypatch, capsys):
    root, panes, _launched = store
    (root / "crew" / "wkr.json").write_text(json.dumps({"role": "worker", "pane": "st-wkr"}))
    panes.verified_actor = "wkr"
    monkeypatch.setenv("SHANTY_AGENT", "wkr")
    assert _st(root, "--pool", "pause") == cli.REFUSED
    assert eph.pool_state(root)["paused"] is False
    assert _st(root, "--pool", "status") == cli.OK
    assert "pool: open" in capsys.readouterr().out


# --- pause and drain --------------------------------------------------------------

def test_pause_queues_fresh_spawns_and_resume_launches_them(store, monkeypatch, capsys):
    root, _panes, launched = store
    monkeypatch.setattr(cli, "_spawn_item_state", lambda a, i: "open")
    kicks = []
    def drain_now(r):
        kicks.append(r)
        return cli.main(["--root", str(r), "agent", "spawn", "--drain"])
    monkeypatch.setattr(eph, "kick_drain", drain_now)
    assert _st(root, "--pool", "pause") == cli.OK
    # A free slot, but paused: the spawn is held as a ticket, not refused.
    assert _st(root, "--ephemeral", "--job", "task", "--repo", "o/n", "--item", "it-1") == cli.OK
    assert "pool is paused by boss" in capsys.readouterr().out
    assert launched == [] and len(eph.tickets(root)) == 1
    assert eph.free_slots(root) == 0
    # A drain while paused launches nothing and keeps the ticket.
    assert _st(root, "--drain") == cli.OK
    assert launched == [] and len(eph.tickets(root)) == 1
    assert _st(root, "--pool", "resume") == cli.OK
    assert kicks and len(launched) == 1 and eph.tickets(root) == []


def test_drain_refuses_new_work_and_holds_the_queue(store, monkeypatch, capsys):
    root, _panes, launched = store
    monkeypatch.setattr(eph, "kick_drain", lambda r: None)
    assert _st(root, "--ephemeral", "--job", "task", "--repo", "o/n", "--item", "it-1") == cli.OK
    assert _st(root, "--ephemeral", "--job", "task", "--repo", "o/n", "--item", "it-2") == cli.OK  # queued
    assert _st(root, "--pool", "drain") == cli.OK
    capsys.readouterr()
    assert _st(root, "--ephemeral", "--job", "task", "--repo", "o/n", "--item", "it-3") == cli.REFUSED
    assert "pool is draining" in capsys.readouterr().err
    assert [t["item"] for t in eph.tickets(root)] == ["it-2"]
    (job,) = eph.live(root)
    assert _st(root, "--stop", job["name"]) == cli.OK
    assert len(launched) == 1                      # nothing launched behind it
    assert _st(root, "--pool", "status") == cli.OK
    out = capsys.readouterr().out
    assert "pool: draining; 0/1 slot(s) live" in out and "drained (no live jobs)" in out


def test_claim_next_launches_nothing_while_paused(tmp_path):
    _ticket(tmp_path, "it-1", 0, NOW, "a" * 12)
    with eph.lock(tmp_path):
        eph.set_pool(tmp_path, actor="boss", now=NOW, paused=True)
    t, notes = eph.claim_next(tmp_path, cap=10, item_state=lambda i: "open", now=NOW)
    assert t is None and "paused" in notes[-1]
    with eph.lock(tmp_path):
        eph.set_pool(tmp_path, actor="boss", now=NOW, paused=False)
    t, _ = eph.claim_next(tmp_path, cap=10, item_state=lambda i: "open", now=NOW)
    assert t is not None and t["item"] == "it-1"


def test_time_under_a_pause_or_drain_does_not_age_a_ticket(tmp_path):
    hour, limit = 3600, 10 * 3600
    _ticket(tmp_path, "it-1", 0, NOW, "a" * 12)
    def pool(at, **change):
        with eph.lock(tmp_path):
            eph.set_pool(tmp_path, actor="boss", now=NOW + at * hour, **change)
    def drain(at, **kw):
        return eph.claim_next(tmp_path, cap=0, item_state=lambda i: "open",
                              now=NOW + at * hour, age_limit_s=limit, **kw)[1]
    pool(4, paused=True)
    _ticket(tmp_path, "it-2", 0, NOW + 20 * hour, "b" * 12)      # queued during the pause
    assert "paused" in drain(30)[-1] and len(eph.tickets(tmp_path)) == 2
    pool(30, draining=True)                                      # the pause becomes a drain
    assert "draining" in drain(50)[-1] and len(eph.tickets(tmp_path)) == 2
    pool(54, paused=False, draining=False)
    pool(55, paused=False, draining=False)                       # a second resume adds nothing
    pool(56, size=3)                                             # nor does a resize
    assert drain(59.9) == [] and len(eph.tickets(tmp_path)) == 2
    assert "disk" in drain(60, disk_hold="disk is low")[-1] and len(eph.tickets(tmp_path)) == 2
    # 4 h before the pause and 6 h after it reach the limit for the first ticket only.
    assert "waited 10h" in drain(60)[0]
    assert [t["item"] for t in eph.tickets(tmp_path)] == ["it-2"]
    assert "waited 10h" in drain(64)[0] and eph.tickets(tmp_path) == []


def test_the_drain_applies_the_configured_age_limit(store, monkeypatch):
    root, _panes, launched = store
    comments = []
    monkeypatch.setattr(cli, "_spawn_item_comment",
                        lambda a, **_: lambda i, b: comments.append((i, b)))
    monkeypatch.setattr(cli, "_spawn_item_state", lambda a, i: "unknown")
    t = _ticket(root, "it-1", 1, 1.0, "1" * 12)          # enqueued near the epoch
    toml = root / "shantytown.toml"
    toml.write_text("[ephemeral]\nmax_agents = 1\nqueue_age_limit_hours = 0\n")
    assert _st(root, "--drain") == cli.OK
    # The empty board marks the priority stale, but a zero limit never expires the ticket.
    assert eph.tickets(root) == [dict(t, priority_missing=True)] and not comments
    toml.write_text("[ephemeral]\nmax_agents = 1\nqueue_age_limit_hours = 48\n")
    assert _st(root, "--drain") == cli.OK
    assert eph.tickets(root) == [] and not launched
    # Lost work is told on the item, like a launch whose claimer died.
    dropped, = eph.dropped(root, time.time())
    assert "waited 48h" in dropped["reason"]
    assert comments[0][0] == "it-1" and "startup failed" in comments[0][1]
    assert "waited 48h" not in comments[0][1]


# --- per-job concurrency -------------------------------------------------------------

def test_per_job_concurrency_queues_over_its_own_cap(tmp_path):
    policy = config.Ephemeral(max_agents=10, limits={"review": {"max_concurrent": 1}})
    _rec(tmp_path, job="review", repo="o/r", pr=1, policy=policy)
    req = eph.Request(job="review", item="it-2", repo="o/r", pr=2)
    with pytest.raises(eph.OverCap, match="over review concurrency: 1/1"):
        eph.plan(req, root=tmp_path, policy=policy, actor="boss", administrator="boss",
                 host=None, now=NOW, role_of=lambda n: "administrator")
    # Another job type is not held by review's cap.
    eph.plan(eph.Request(job="task", item="it-3"), root=tmp_path, policy=policy,
             actor="boss", administrator="boss", host=None, now=NOW,
             role_of=lambda n: "administrator")


def test_the_drain_skips_a_ticket_whose_job_is_at_its_concurrency(tmp_path):
    policy = config.Ephemeral(max_agents=10, limits={"task": {"max_concurrent": 1}})
    _rec(tmp_path, job="task", policy=policy)
    _ticket(tmp_path, "it-2", 0, NOW, "b" * 12)
    r = eph.routing(policy)
    assert r["job_caps"] == {"task": 1}
    t, _ = eph.claim_next(tmp_path, now=NOW, item_state=lambda i: "open", **r)
    assert t is None
    t, _ = eph.claim_next(tmp_path, now=NOW, item_state=lambda i: "open",
                          **dict(r, job_caps={}))
    assert t is not None


def test_config_reads_max_concurrent_and_queue_ttl(tmp_path):
    (tmp_path / "shantytown.toml").write_text(
        "[ephemeral]\nqueue_ttl_minutes = 30\nqueue_age_limit_hours = 48\n[ephemeral.limits.review]\nmax_concurrent = 2\n")
    cfg = config.load(tmp_path)
    assert cfg.ephemeral.queue_ttl_minutes == 30
    assert cfg.ephemeral.queue_age_limit_hours == 48
    assert config.Ephemeral().queue_age_limit_hours * 3600 == eph.QUEUE_TTL_S
    assert cfg.ephemeral.limits["review"]["max_concurrent"] == 2
    (tmp_path / "shantytown.toml").write_text(
        "[ephemeral.limits.review]\nmax_concurrent = 0\n")
    with pytest.raises(config.ConfigError, match="max_concurrent must be an integer >= 1"):
        config.load(tmp_path)


# --- queue TTL ----------------------------------------------------------------------

def test_an_overdue_ticket_is_reported_once_and_stays_queued(tmp_path):
    _ticket(tmp_path, "it-old", 1, NOW, "c" * 12)
    _ticket(tmp_path, "it-new", 1, NOW + 3500, "d" * 12)
    events, comments = [], []
    later = NOW + 3601
    with eph.lock(tmp_path):
        lines = eph.report_overdue(tmp_path, "boss", 60, later,
                                   persist_event=lambda **kw: events.append(kw),
                                   comment=lambda i, b: comments.append((i, b)))
    assert len(lines) == 1 and "reported" in lines[0]
    assert events[0]["to"] == "boss" and events[0]["item"] == "it-old"
    assert comments[0][0] == "it-old" and "past the 60m queue TTL" in comments[0][1]
    assert {t["item"] for t in eph.tickets(tmp_path)} == {"it-old", "it-new"}
    assert "OVERDUE" in eph.render_tickets(eph.tickets(tmp_path), later)[0]
    with eph.lock(tmp_path):
        assert eph.report_overdue(tmp_path, "boss", 60, later + 60,
                                  persist_event=lambda **kw: events.append(kw),
                                  comment=lambda i, b: comments.append((i, b))) == []
    assert len(events) == 1


@pytest.mark.parametrize("hours,says", [
    (48, "dropped after 48h in the queue"), (0, "No queue age limit is set")])
def test_the_tend_notice_names_the_configured_queue_age_limit(store, monkeypatch, hours, says):
    """Both legs, through the sweep that sends them: naming only the TTL, the
    notice read as an expiry, and naming the default would be wrong here."""
    root, _panes, _launched = store
    (root / "shantytown.toml").write_text(
        "[ephemeral]\nmax_agents = 1\nqueue_ttl_minutes = 1\n"
        f"queue_age_limit_hours = {hours}\n")
    comments, events = [], []
    monkeypatch.setattr(cli, "_spawn_item_comment",
                        lambda a, **_: lambda i, b: comments.append(b))
    monkeypatch.setattr("shantytown.events.FilesEvents.persist",
                        lambda self, **kw: events.append(kw))
    _ticket(root, "it-1", 1, 1.0, "2" * 12)
    assert _st(root, "--reap") == cli.OK
    [event] = [e for e in events if e["reason"] == "ephemeral-queue-ttl"]
    assert event["rose"] is True                  # still blocks a stop, as before
    for text in (*comments, event["detail"]):
        assert says in text and "168h" not in text
        assert "--stop" in text                   # the detail's length cap cut nothing
    # An alert ticket has its own recheck limit, and a caller that did not read
    # the setting names no limit: neither may quote this one or the default.
    t = _ticket(root, "it-2", 1, 1.0, "3" * 12)
    for text in (eph.overdue_text(dict(t, alert_event="e"), 1, NOW, hours),
                 eph.overdue_text(t, 1, NOW)):
        assert "dropped after" not in text and "No queue age limit" not in text


def test_an_overdue_ticket_nobody_heard_about_is_retried_never_silent(tmp_path):
    _ticket(tmp_path, "it-old", 1, NOW, "e" * 12)
    def down(*a, **kw):
        raise OSError("down")
    with eph.lock(tmp_path):
        lines = eph.report_overdue(tmp_path, "boss", 60, NOW + 7200,
                                   persist_event=down, comment=down)
    assert "NOT reported, retried next sweep" in lines[0]
    assert eph.overdue(tmp_path, 60, NOW + 7200)          # still due a report


def test_a_ttl_of_zero_reports_nothing(tmp_path):
    _ticket(tmp_path, "it-old", 1, NOW - 10 ** 6, "f" * 12)
    assert eph.overdue(tmp_path, 0, NOW) == []


def test_the_tend_reap_sweep_reports_an_overdue_ticket(store, monkeypatch, capsys):
    root, _panes, _launched = store
    (root / "shantytown.toml").write_text(
        "[ephemeral]\nmax_agents = 1\nqueue_ttl_minutes = 1\n")
    comments = []
    monkeypatch.setattr(cli, "_spawn_item_comment",
                        lambda a, **_: lambda i, b: comments.append((i, b)))
    t = _ticket(root, "it-1", 1, 1.0, "1" * 12)          # enqueued near the epoch
    assert _st(root, "--reap") == cli.OK
    assert f"{t['id']} past queue TTL (1m): reported" in capsys.readouterr().err
    assert comments and comments[0][0] == "it-1"
    assert eph.read_ticket(root, t["id"])["overdue_reported_at"]


def _status(root, **settings):
    policy = config.Ephemeral(**settings)
    return "\n".join(eph.pool_status(root, policy, policy.max_agents, NOW))


def test_idle_pool_separates_reserves_without_creating_state(tmp_path):
    out = _status(tmp_path, max_agents=7, priority_slots=2, recruit_reserve=1)
    assert "5 general, 2 P0 only; queue empty" in out
    assert "Chaski ready-work events (ranked drain off); 4 recruitable" in out
    assert "UNKNOWN (no local admission)" in out
    assert "last ranked ready read" not in out
    assert not list(tmp_path.iterdir())


def test_only_p0_fits_and_held_reason_appears_once(tmp_path):
    _rec(tmp_path, priority=2)
    _ticket(tmp_path, "ordinary", 1, NOW, "1" * 12)
    _ticket(tmp_path, "urgent", 0, NOW, "2" * 12)
    held = _ticket(tmp_path, "later", 0, NOW, "3" * 12)
    eph._put(tmp_path, dict(held, held="retry this later", not_before=NOW + 30))
    out = _status(tmp_path, max_agents=2, priority_slots=1)
    assert "0 general, 1 P0 only" in out
    assert out.count("fits P0 reserve") == out.count("blocked: P0 only") == 1
    assert out.count("retry this later") == out.count("blocked: retry delay") == 1
    assert eph.read_ticket(tmp_path, held["id"])["not_before"] == NOW + 30


def test_ticket_fit_uses_local_caps_and_item_wait(tmp_path):
    t = _ticket(tmp_path, "first", 1, NOW, "1" * 12)
    assert "blocked: harness cap" in _status(tmp_path, max_agents=3, max_agents_by_harness={"claude": 0})
    eph._put(tmp_path, dict(t, auto_harness=True))
    assert "fits general" in _status(tmp_path, max_agents=3, max_agents_by_harness={"claude": 0})
    assert "blocked: job cap" in _status(tmp_path, max_agents=3, limits={"task": {"max_concurrent": 0}})
    eph._put(tmp_path, dict(t, waits_on={"until": NOW + 30, "why": "dependency pending"}))
    out = _status(tmp_path, max_agents=3)
    assert "blocked: item wait" in out and out.count("dependency pending") == 1
    assert "fits general" not in out


@pytest.mark.parametrize("reason", ["proof_budget", "private", ["private"], None])
def test_ranked_status_only_displays_known_reasons(tmp_path, reason):
    path = eph.ledger_dir(tmp_path) / "recruit.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"at": NOW, "candidates": None, "unknown_reason": reason}))
    out = _status(tmp_path, max_agents=3, recruit=True)
    suffix = " (proof_budget)" if reason == "proof_budget" else ""
    assert f"last ranked ready read: 0m ago, candidates UNKNOWN{suffix}" in out.splitlines()
    assert "private" not in out


def test_event_and_ranked_evidence_are_independent(tmp_path):
    t = _ticket(tmp_path, "first", 1, NOW - 60, "1" * 12)
    eph._put(tmp_path, dict(t, recruit={"source": "chaski:ready-work"}))
    path = eph.ledger_dir(tmp_path) / "recruit.json"
    path.write_text(json.dumps({"at": NOW - 3600, "candidates": 0, "skipped": {"claimed": 3}}))
    out = _status(tmp_path, max_agents=3, recruit=True)
    assert "last local ready-work admission: 1m ago" in out
    assert "last ranked ready read: 60m ago (stale), 0 candidate(s) then; skipped claimed 3" in out


@pytest.mark.parametrize("data", [None, "{", "null", '{"at": 10, "candidates": null}'])
def test_missing_or_bad_ranked_evidence_is_not_zero(tmp_path, data):
    path = eph.ledger_dir(tmp_path) / "recruit.json"
    if data is not None:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(data)
    out = _status(tmp_path, max_agents=3, recruit=True)
    assert "UNKNOWN" in out.split("last ranked ready read: ")[1].splitlines()[0]
    assert "0 candidate" not in out


def test_unreadable_ticket_is_not_an_empty_queue(tmp_path):
    t = _ticket(tmp_path, "first", 1, NOW, "1" * 12)
    eph._ticket_path(tmp_path, t["id"]).write_text("{")
    out = _status(tmp_path, max_agents=3)
    assert "capacity UNKNOWN" in out and "queue empty" not in out


def test_pending_claim_uses_capacity_before_another_ticket_can_fit(tmp_path):
    t = _ticket(tmp_path, "launching", 1, NOW, "1" * 12)
    eph._put(tmp_path, dict(t, state=eph.CLAIMED, claimed_at=NOW))
    _ticket(tmp_path, "second", 1, NOW, "2" * 12)
    out = _status(tmp_path, max_agents=1)
    assert "unused after 1 pending claim(s): 0 general" in out
    assert out.count("blocked: pool full") == 1
    assert "fits general" not in out


@pytest.mark.parametrize("pending,queued,expected", [(2, 0, True), (0, 2, False)])
def test_ticket_fit_matches_claimable_across_priorities(tmp_path, pending, queued, expected):
    t = _ticket(tmp_path, "launching", pending, NOW, "1" * 12)
    claim = dict(t, state=eph.CLAIMED, claimed_at=NOW)
    eph._put(tmp_path, claim)
    ticket = _ticket(tmp_path, "second", queued, NOW, "2" * 12)
    caps = eph.routing(config.Ephemeral(max_agents=1))
    ready = eph.claimable([ticket], [], [claim], NOW, **caps)
    assert bool(ready) is expected
    out = _status(tmp_path, max_agents=1)
    assert "unused after 1 pending claim(s): 0 general" in out
    assert ("fits general" in out) is expected
    assert ("blocked: pool full" in out) is not expected


def test_pending_p0_uses_last_reserved_slot(tmp_path):
    _rec(tmp_path, priority=2)
    t = _ticket(tmp_path, "launching", 0, NOW, "1" * 12)
    eph._put(tmp_path, dict(t, state=eph.CLAIMED, claimed_at=NOW))
    out = _status(tmp_path, max_agents=2, priority_slots=1)
    assert "unused after 1 pending claim(s): 0 general, 0 P0 only" in out
    assert "priority slots: 1 only for P0, 0 free" in out


@pytest.mark.parametrize("relaunched", [False, True])
@pytest.mark.parametrize("receipt", [False, True])
def test_capacity_retry_does_not_refresh_event(tmp_path, relaunched, receipt):
    from shantytown import pr_events, recruit

    event_id = "a" * 64
    original = _rec(tmp_path, now=NOW - 7100, queued_since=NOW - 7200,
                    request_id=event_id, spawned_by=recruit.REQUESTER,
                    recruit={"requester": "chaski", "source": recruit.READY_WORK_SOURCE},
                    ended_at=NOW - 60, usage_limit={"reset_at": NOW - 30})
    retry = eph._usage_ticket(original)
    if receipt:
        event = dict(original, event_id=event_id, reason=pr_events.READY_WORK, revision=1)
        pr_events.settle(tmp_path, event, "admitted", NOW - 7200, "ready-work queued original (claude)")
    # A relaunch can outlive the original job in the hot ledger.
    jobs, queued = [], [retry]
    if relaunched:
        jobs = [dict(original, queued_since=eph._waits_since(retry), spawned_at=NOW - 10,
                     ticket=retry["id"], ended_at=None)]
        queued = []
    lines = recruit.status_lines(tmp_path, config.Ephemeral(max_agents=3),
                                 eph.pool_state(tmp_path), jobs, queued, NOW)
    expected = "120m ago (stale)" if receipt else "UNKNOWN"
    assert expected in lines[1]
    assert "check the event feed" in lines[1]


def test_recruitable_room_with_live_p0_and_waiting_tickets(tmp_path):
    _rec(tmp_path, priority=0)
    waiting = _ticket(tmp_path, "waiting", 2, NOW, "1" * 12)
    eph._put(tmp_path, dict(waiting, waits_on={"until": NOW + 60, "why": "dependency"}))
    held = _ticket(tmp_path, "held", 2, NOW, "2" * 12)
    eph._put(tmp_path, dict(held, held="busy", not_before=NOW + 60))
    assert "1 recruitable slot" in _status(tmp_path, max_agents=2, priority_slots=1)
    eph._put(tmp_path, dict(held, not_before=NOW + 60))
    assert "0 recruitable slot" in _status(tmp_path, max_agents=2, priority_slots=1)


@pytest.mark.parametrize("lane,auto,claude_cap,priority,expected", [
    ("claude", False, 2, 1, "blocked: startup hold"),
    ("claude", True, 2, 0, "blocked: startup hold"),
    ("codex", True, 0, 0, "blocked: startup hold"),
    ("codex", True, 2, 1, "fits general"),
    ("codex", True, 2, 0, "fits P0 reserve"),
])
def test_ticket_fit_observes_startup_holds(tmp_path, lane, auto, claude_cap, priority, expected):
    from shantytown import queue_startup

    ticket = _ticket(tmp_path, "first", priority, NOW, "1" * 12)
    ticket = dict(ticket, auto_harness=auto)
    eph._put(tmp_path, ticket)
    for _ in range(2):
        queue_startup.record(tmp_path, lane, queued=True, delivered=False,
                             failure="no composer on screen; nothing typed")
    settings = dict(max_agents=2, priority_slots=1, max_agents_by_harness={"claude": claude_cap})
    caps = eph.queue_routing(tmp_path, config.Ephemeral(**settings))
    ready = eph.claimable([ticket], [], [], NOW, **caps)
    assert bool(ready) == expected.startswith("fits")
    out = _status(tmp_path, **settings)
    assert ("fits " in out) == bool(ready), out
    assert expected in out
    assert queue_startup.held(tmp_path) == {lane}
    assert eph.read_ticket(tmp_path, ticket["id"]) == ticket


def test_ticket_fit_unknown_when_guard_unreadable(tmp_path):
    _ticket(tmp_path, "first", 0, NOW, "1" * 12)
    guard = eph.ledger_dir(tmp_path) / "queue-startup.json"
    guard.write_text("invalid")
    out = _status(tmp_path, max_agents=2, priority_slots=1)
    assert "capacity UNKNOWN: unreadable startup holds" in out
    assert "first" in out and "fits " not in out and "recruitable" not in out
    assert guard.read_text() == "invalid"


def test_uncertain_startup_blocks_only_affected_lane(tmp_path):
    _ticket(tmp_path, "first", 0, NOW, "1" * 12)
    other = _ticket(tmp_path, "second", 1, NOW, "2" * 12)
    eph._put(tmp_path, dict(other, harness="codex"))
    marker = eph.ledger_dir(tmp_path) / ".queue-startup-unknown" / "claude"
    marker.parent.mkdir()
    marker.touch()
    out = _status(tmp_path, max_agents=2, priority_slots=1)
    assert "blocked: startup hold" in out and "fits P0" not in out
    assert "fits general" in out and marker.exists()
