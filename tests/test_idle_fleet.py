"""IdleFleetAlerter — the NEGLECTED / idle-fleet push (aegis-nk0e).

The soft half of Rule Zero: when free feedable workers and dispatchable beads
coexist, PUSH the coordinator. The coordinator stalled tonight — handled one
question and stopped while nine agents sat idle with a full ready queue — which is
the same invisible failure w0kk fixed for blocked workers. These tests pin the
push, the dedup (still-idle does not re-spam; newly-idle does), the dark
exclusion (reused from feed_check), and FAIL-OPEN.
"""
from __future__ import annotations

from shantytown.answer import Answer
import json

import pytest

from shantytown import notify
from shantytown import input_box
from shantytown.feed_audit import FeedAudit
from shantytown.notify import IdleFleetAlerter, _idle_fleet_message
from shantytown.protocols import Agent
from types import SimpleNamespace


class _Reg:
    def __init__(self, agents):
        self._a = {x.name: x for x in agents}

    def all(self):
        return Answer.complete_read(list(self._a.values()), how="test registry")

    def get(self, name):
        return self._a[name]


class _Panes:
    def __init__(self, live):
        self._live = set(live)
        self.sent = []

    def exists(self, pane):
        return pane in self._live

    def send(self, pane, text):
        self.sent.append((pane, text))


def _world(tmp_path, admin_pane="p-sattler"):
    reg = _Reg([
        Agent(name="sattler", role="administrator", pane=admin_pane),
        Agent(name="weaver", role="worker", reports_to="sattler", pane="p-weaver"),
        Agent(name="kelly", role="worker", reports_to="sattler", pane="p-kelly"),
    ])
    panes = _Panes({admin_pane, "p-weaver", "p-kelly"})
    return reg, panes


READY = [{"id": "aegis-9", "title": "fix the thing"}]


def _alerter(tmp_path, reg, panes, free, ready=READY):
    # free_feedable_workers and _bd_ready are the two seams reused from feed_check;
    # stub them so the test drives dedup/push without tmux or bd.
    return IdleFleetAlerter(
        tmp_path, reg, panes, runtime=None,
        bd_ready=lambda: ready,
        log=lambda m: None), free


# --- the push, to the coordinator -------------------------------------------

def test_pushes_the_coordinator_when_free_and_work_coexist(tmp_path, monkeypatch):
    reg, panes = _world(tmp_path)
    monkeypatch.setattr("shantytown.feed_check.free_feedable_workers",
                        lambda *a, **k: ["kelly", "weaver"])
    a = IdleFleetAlerter(tmp_path, reg, panes, runtime=None,
                         bd_ready=lambda: READY)
    newly = a.sweep(reg.all().exact())

    assert sorted(newly) == ["kelly", "weaver"]
    assert len(panes.sent) == 1
    pane, text = panes.sent[0]
    assert pane == "p-sattler"                    # the coordinator, not a worker
    assert "kelly" in text and "weaver" in text and "aegis-9" in text
    assert "DISPATCH" in text


def test_stood_down_fleet_is_logged_and_never_alerted(tmp_path, monkeypatch):
    reg, panes = _world(tmp_path)
    (tmp_path / "shantytown.toml").write_text("[fleet]\nstood_down = true\n")
    monkeypatch.setattr("shantytown.feed_check.free_feedable_workers",
                        lambda *a, **k: ["kelly", "weaver"])
    log = []
    a = IdleFleetAlerter(tmp_path, reg, panes, runtime=None,
                         bd_ready=lambda: READY, log=log.append)

    assert a.sweep(reg.all().exact()) == []
    assert panes.sent == []
    assert log == ["idle-fleet: fleet stood down — correctly not alerting"]


# --- dedup: still-idle silent, newly-idle alerts ----------------------------

def test_a_still_idle_fleet_does_not_re_spam(tmp_path, monkeypatch):
    reg, panes = _world(tmp_path)
    monkeypatch.setattr("shantytown.feed_check.free_feedable_workers",
                        lambda *a, **k: ["kelly", "weaver"])
    mk = lambda: IdleFleetAlerter(tmp_path, reg, panes, None, bd_ready=lambda: READY)
    assert sorted(mk().sweep(reg.all().exact())) == ["kelly", "weaver"]   # first: push
    assert mk().sweep(reg.all().exact()) == []                            # same set: silent
    assert mk().sweep(reg.all().exact()) == []
    assert len(panes.sent) == 1, "a still-idle fleet was re-spammed"


def test_a_newly_idle_agent_re_alerts(tmp_path, monkeypatch):
    reg, panes = _world(tmp_path)
    seq = [["kelly"], ["kelly", "weaver"]]        # weaver becomes idle later
    monkeypatch.setattr("shantytown.feed_check.free_feedable_workers",
                        lambda *a, **k: seq[0])
    a1 = IdleFleetAlerter(tmp_path, reg, panes, None, bd_ready=lambda: READY)
    assert a1.sweep(reg.all().exact()) == ["kelly"]
    monkeypatch.setattr("shantytown.feed_check.free_feedable_workers",
                        lambda *a, **k: seq[1])
    a2 = IdleFleetAlerter(tmp_path, reg, panes, None, bd_ready=lambda: READY)
    assert a2.sweep(reg.all().exact()) == ["weaver"], "the newly-idle agent must alert"
    assert len(panes.sent) == 2


def test_a_worker_that_leaves_free_is_re_armed(tmp_path, monkeypatch):
    reg, panes = _world(tmp_path)
    monkeypatch.setattr("shantytown.feed_check.free_feedable_workers", lambda *a, **k: ["kelly"])
    assert IdleFleetAlerter(tmp_path, reg, panes, None, bd_ready=lambda: READY).sweep(reg.all().exact()) == ["kelly"]
    # kelly gets dispatched (no longer free) -> ledger forgets it.
    monkeypatch.setattr("shantytown.feed_check.free_feedable_workers", lambda *a, **k: [])
    assert IdleFleetAlerter(tmp_path, reg, panes, None, bd_ready=lambda: READY).sweep(reg.all().exact()) == []
    # kelly goes idle AGAIN -> fresh episode, alerts again.
    monkeypatch.setattr("shantytown.feed_check.free_feedable_workers", lambda *a, **k: ["kelly"])
    assert IdleFleetAlerter(tmp_path, reg, panes, None, bd_ready=lambda: READY).sweep(reg.all().exact()) == ["kelly"]


# --- no false alert: free but no work, or dark-only -------------------------

def test_free_workers_but_no_dispatchable_work_does_not_alert(tmp_path, monkeypatch):
    reg, panes = _world(tmp_path)
    monkeypatch.setattr("shantytown.feed_check.free_feedable_workers", lambda *a, **k: ["kelly"])
    # ready beads all dark-assigned -> dispatchable() returns [] -> not neglect.
    a = IdleFleetAlerter(tmp_path, reg, panes, None,
                         bd_ready=lambda: [{"id": "x", "assignee": "crew/arnold"}])
    assert a.sweep(reg.all().exact()) == []
    assert panes.sent == []
    # and it did NOT record kelly, so when work appears the alert fires.
    monkeypatch.setattr("shantytown.feed_check.free_feedable_workers", lambda *a, **k: ["kelly"])
    a2 = IdleFleetAlerter(tmp_path, reg, panes, None, bd_ready=lambda: READY)
    assert a2.sweep(reg.all().exact()) == ["kelly"]


def test_no_free_workers_is_silent(tmp_path, monkeypatch):
    reg, panes = _world(tmp_path)
    monkeypatch.setattr("shantytown.feed_check.free_feedable_workers", lambda *a, **k: [])
    a = IdleFleetAlerter(tmp_path, reg, panes, None, bd_ready=lambda: READY)
    assert a.sweep(reg.all().exact()) == [] and panes.sent == []


def test_tend_resumes_idle_codex_lead_with_active_anchor(tmp_path, monkeypatch):
    """The belt covers the live failure: Stop resumed once, then Codex idled
    mid-anchor.  Leads are resumable but never become general free capacity."""
    reg = _Reg([
        Agent(name="sattler", role="administrator", pane="p-admin"),
        Agent(name="dearing", role="lead", reports_to="sattler", pane="p-dearing"),
    ])
    panes = _Panes({"p-admin", "p-dearing"})
    active = [{"id": "aegis-pimvc", "title": "keeper allocation",
               "assignee": "beads_aegis/crew/dearing"}]
    monkeypatch.setattr("shantytown.feed_check.free_feedable_workers",
                        lambda *a, **k: [])
    monkeypatch.setattr("shantytown.feed_check.idle_resumable_codex",
                        lambda *a, **k: ["dearing"])
    monkeypatch.setattr("shantytown.feed_check.bd_cwd", lambda reg: None)
    alerter = IdleFleetAlerter(
        tmp_path, reg, panes, runtime=None, bd_ready=lambda: [],
        bd_in_progress=lambda cwd: active)

    assert alerter.sweep(reg.all().exact()) == ["dearing"]
    assert panes.sent == [("p-dearing", panes.sent[0][1])]
    assert "HAUL RESUME: aegis-pimvc" in panes.sent[0][1]
    assert "p-admin" not in [pane for pane, _ in panes.sent]
    # A submitted wake is not proof a turn started.
    assert alerter.sweep(reg.all().exact()) == ["dearing"]


# --- FAIL OPEN --------------------------------------------------------------

def test_a_broken_detector_stays_quiet(tmp_path, monkeypatch):
    reg, panes = _world(tmp_path)
    def boom(*a):
        raise RuntimeError("tmux gone")
    monkeypatch.setattr("shantytown.feed_check.free_feedable_workers", boom)
    a = IdleFleetAlerter(tmp_path, reg, panes, None, bd_ready=lambda: READY)
    assert a.sweep(reg.all().exact()) == [] and panes.sent == []


def test_a_bd_hiccup_does_not_alert_and_leaves_it_pending(tmp_path, monkeypatch):
    reg, panes = _world(tmp_path)
    monkeypatch.setattr("shantytown.feed_check.free_feedable_workers", lambda *a, **k: ["kelly"])
    def bd_boom():
        raise RuntimeError("bd down")
    a = IdleFleetAlerter(tmp_path, reg, panes, None, bd_ready=bd_boom)
    assert a.sweep(reg.all().exact()) == []               # fail-open, no push
    assert panes.sent == []
    # bd recovers -> kelly (never recorded) alerts.
    a2 = IdleFleetAlerter(tmp_path, reg, panes, None, bd_ready=lambda: READY)
    monkeypatch.setattr("shantytown.feed_check.free_feedable_workers", lambda *a, **k: ["kelly"])
    assert a2.sweep(reg.all().exact()) == ["kelly"]


def test_an_unreachable_coordinator_is_not_recorded(tmp_path, monkeypatch):
    # no admin pane live -> push_to_admin returns None -> not recorded, retried.
    reg, panes = _world(tmp_path, admin_pane="p-down")
    panes._live.discard("p-down")
    monkeypatch.setattr("shantytown.feed_check.free_feedable_workers", lambda *a, **k: ["kelly"])
    a = IdleFleetAlerter(tmp_path, reg, panes, None, bd_ready=lambda: READY)
    assert a.sweep(reg.all().exact()) == []
    # admin comes back -> retry fires.
    panes._live.add("p-down")
    a2 = IdleFleetAlerter(tmp_path, reg, panes, None, bd_ready=lambda: READY)
    monkeypatch.setattr("shantytown.feed_check.free_feedable_workers", lambda *a, **k: ["kelly"])
    assert a2.sweep(reg.all().exact()) == ["kelly"]


def test_the_message_names_who_is_free_and_what_is_ready():
    msg = _idle_fleet_message(["kelly", "weaver"], ["weaver"], [("aegis-9", "fix the thing")])
    assert "kelly" in msg and "weaver" in msg and "aegis-9" in msg
    assert "newly idle: weaver" in msg
    assert "DISPATCH" in msg and "RULE ZERO" in msg


# --- the haul groundwork (aegis-wjgt): assigned = self-feeding -------------

def _hauling_world(tmp_path, monkeypatch, in_progress=None, context_k=None,
                   claims=None, ready=None, input_verdict=input_box.GHOST,
                   audit=None):
    """One idle worker with an ASSIGNED ready bead, one admin to (not) alert.

    in_progress may be a list (the bd answer) or an Exception instance (bd
    unreadable — the feed-nobody fail-safe)."""
    reg = _Reg([Agent(name="sattler", role="administrator", pane="p-admin"),
                Agent(name="billy", role="worker", pane="p-billy")])
    panes = _Panes({"p-admin", "p-billy"})
    monkeypatch.setattr("shantytown.feed_check.free_feedable_workers",
                        lambda *a, **k: ["billy"])
    monkeypatch.setattr("shantytown.feed_check.bd_cwd", lambda reg: None)
    if claims is not None:
        # **kw, not a fixed arity: bd_claim gained root/reg when the dispatcher's
        # WRITE was routed to br (aegis-mxgzh). A fixed-arity double raises
        # TypeError into the caller's best-effort except, so the claim silently
        # does not happen and the double records nothing — which is exactly how
        # this test failed when the signature moved.
        monkeypatch.setattr("shantytown.feed_check.bd_claim",
                            lambda cwd, nid, **kw: claims.append(nid))
    if ready is None:
        ready = [{"id": "aegis-9", "title": "queued work",
                  "assignee": "beads_aegis/crew/billy"}]

    monkeypatch.setattr("shantytown.feed_check.bd_show",
                        lambda cwd, nid, **kw: next(
                            (dict(status="open", **row) for row in ready
                             if row["id"] == nid), {}))

    def bd_in_progress(cwd):
        if isinstance(in_progress, Exception):
            raise in_progress
        return in_progress or []

    return IdleFleetAlerter(tmp_path, reg, panes, runtime=None,
                            bd_ready=lambda: ready,
                            bd_in_progress=bd_in_progress,
                            context_k=(lambda w: context_k),
                            input_preflight=lambda _w: SimpleNamespace(
                                verdict=input_verdict, detail="test verdict"),
                            audit=audit, log=lambda m: None), panes


def test_an_already_idle_hauler_is_FED_its_next_bead_not_the_coordinator(tmp_path, monkeypatch):
    """The already-idle gap, closed: an idle worker never stops again on its
    own, so tend is the second advance trigger — it FEEDS the actual next bead
    (claimed, named, same voice as the stop hook), and the coordinator hears
    NOTHING."""
    claims = []
    alerter, panes = _hauling_world(tmp_path, monkeypatch, claims=claims)
    assert alerter.sweep([]) == ["billy"]
    targets = [p for p, _ in panes.sent]
    assert "p-billy" in targets, "the worker must be fed"
    assert "p-admin" not in targets, "the coordinator must hear nothing"
    (_, msg), = [x for x in panes.sent if x[0] == "p-billy"]
    assert "HAUL" in msg and "aegis-9" in msg
    # This fixture supplies rows, not a configured tracker. Never guess a board.
    assert "routing is unproven" in msg and "br show" not in msg
    assert claims == ["aegis-9"], "the fed bead is claimed in_progress"


def test_the_feed_retries_each_idle_tick(tmp_path, monkeypatch):
    alerter, panes = _hauling_world(tmp_path, monkeypatch, claims=[])
    alerter.sweep([])
    alerter.sweep([])
    alerter.sweep([])
    assert len([p for p, _ in panes.sent if p == "p-billy"]) == 3


def test_natural_feed_journals_acted_on_with_backend_and_window(tmp_path, monkeypatch):
    audit = FeedAudit(tmp_path, window_id="pass-7")
    alerter, panes = _hauling_world(tmp_path, monkeypatch, claims=[], audit=audit)
    assert alerter.sweep([]) == ["billy"]
    rows = [json.loads(line) for line in audit.path.read_text().splitlines()]
    landed = [r for r in rows if r["leg"] == "delivery" and r["acted_on"]]
    assert len(landed) == 1
    assert landed[0] | {"window_id": "pass-7", "worker": "billy",
                        "item": "aegis-9", "backend": "bd"} == landed[0]
    assert landed[0]["eligible"] and landed[0]["attempted"]
    assert landed[0]["state"] == "input_sent"
    assert landed[0]["serve_id"]
    (_, delivered), = panes.sent
    assert f"[st serve:{landed[0]['serve_id']} worker:billy]" in delivered


def test_replaying_the_same_pass_does_not_redispatch(tmp_path, monkeypatch):
    audit = FeedAudit(tmp_path, window_id="same-pass")
    first, panes = _hauling_world(tmp_path, monkeypatch, claims=[], audit=audit)
    assert first.sweep([]) == ["billy"]
    (tmp_path / "notify" / "idle_fleet.json").unlink()
    second, _ = _hauling_world(tmp_path, monkeypatch, claims=[], audit=audit)
    second._panes = panes
    assert second.sweep([]) == []
    assert len(panes.sent) == 1
    rows = [json.loads(line) for line in audit.path.read_text().splitlines()]
    assert any(r["leg"] == "replay" and r["refused"] for r in rows)


def test_ghost_preflight_is_empty_but_typed_and_unknown_fail_closed(tmp_path, monkeypatch):
    for verdict, should_send in ((input_box.GHOST, True),
                                 (input_box.TYPED, False),
                                 (input_box.UNKNOWN, False)):
        root = tmp_path / verdict
        audit = FeedAudit(root, window_id=verdict)
        alerter, panes = _hauling_world(root, monkeypatch, claims=[],
                                        input_verdict=verdict, audit=audit)
        assert bool(alerter.sweep([])) is should_send
        assert bool(panes.sent) is should_send
        rows = [json.loads(line) for line in audit.path.read_text().splitlines()]
        input_rows = [r for r in rows if r["leg"] == "input"]
        assert len(input_rows) == 1
        assert input_rows[0]["acted_on"] is should_send
        assert input_rows[0]["refused"] is (not should_send)


def test_backend_failure_is_loud_fail_open_and_audited(tmp_path, monkeypatch):
    log = []
    audit = FeedAudit(tmp_path, window_id="broken-pass")
    alerter, _ = _hauling_world(tmp_path, monkeypatch, audit=audit)
    alerter._bd_ready = lambda: (_ for _ in ()).throw(RuntimeError("backend down"))
    alerter._log = log.append
    assert alerter.sweep([]) == []
    assert any("FAILED" in line and "fail-open" in line for line in log)
    rows = [json.loads(line) for line in audit.path.read_text().splitlines()]
    assert any(r["leg"] == "feed" and r["refused"]
               and "backend down" in r["reason"] for r in rows)


def test_an_open_anchor_does_NOT_block_the_feed(tmp_path, monkeypatch):
    """The u13t wedge, closed (INVERTS the old active-anchor guard): the pane
    is IDLE, so an in_progress anchor is not being worked NOW — it is pending
    human review, parked on a HITL blocker, or a forgotten close. The old
    blanket skip stranded the queue forever (worker never re-stops, tend logged
    "not fed" every pass, coordinator got pinged — the dominant Rule-Zero toil
    source, 3x in one session). Drain safety lives in the once-per-idle-episode
    dedup, not in this guard."""
    claims = []
    alerter, panes = _hauling_world(
        tmp_path, monkeypatch, claims=claims,
        in_progress=[{"id": "aegis-1", "assignee": "billy"}])
    assert alerter.sweep([]) == ["billy"], "idle + open anchor must still feed"
    (_, msg), = [x for x in panes.sent if x[0] == "p-billy"]
    assert "aegis-9" in msg and claims == ["aegis-9"]


def test_the_fed_bead_is_never_the_open_anchor_itself(tmp_path, monkeypatch):
    """If the open anchor somehow also appears in the ready queue (bd edge),
    the feed picks the NEXT bead — never re-feeds what the worker already
    holds. Exactly one claim."""
    claims = []
    ready = [{"id": "aegis-1", "title": "the open anchor",
              "assignee": "beads_aegis/crew/billy"},
             {"id": "aegis-9", "title": "queued work",
              "assignee": "beads_aegis/crew/billy"},
             {"id": "aegis-10", "title": "more queued work",
              "assignee": "beads_aegis/crew/billy"}]
    alerter, panes = _hauling_world(
        tmp_path, monkeypatch, claims=claims, ready=ready,
        in_progress=[{"id": "aegis-1", "assignee": "billy"}])
    assert alerter.sweep([]) == ["billy"]
    (_, msg), = [x for x in panes.sent if x[0] == "p-billy"]
    assert "aegis-9" in msg, "feeds the first bead that is not the anchor"
    assert claims == ["aegis-9"], "claims exactly one, and not the anchor"


def test_a_queue_that_is_only_the_open_anchor_is_not_fed(tmp_path, monkeypatch):
    """Nothing to feed that the worker does not already hold -> no feed, no
    claim, no coordinator ping."""
    claims = []
    ready = [{"id": "aegis-1", "title": "the open anchor",
              "assignee": "beads_aegis/crew/billy"}]
    alerter, panes = _hauling_world(
        tmp_path, monkeypatch, claims=claims, ready=ready,
        in_progress=[{"id": "aegis-1", "assignee": "billy"}])
    assert alerter.sweep([]) == []
    assert panes.sent == [] and claims == []


def test_an_unreadable_in_progress_set_feeds_nobody(tmp_path, monkeypatch):
    """bd unreadable -> cannot tell which beads the worker holds -> the
    fail-safe survives the u13t inversion: feed NOBODY rather than guess."""
    claims = []
    alerter, panes = _hauling_world(
        tmp_path, monkeypatch, claims=claims,
        in_progress=RuntimeError("bd down"))
    assert alerter.sweep([]) == []
    assert panes.sent == [] and claims == []


def test_the_feed_with_open_anchor_retries_each_idle_tick(tmp_path, monkeypatch):
    """An existing anchor does not suppress the next ready-item wake."""
    alerter, panes = _hauling_world(
        tmp_path, monkeypatch, claims=[],
        in_progress=[{"id": "aegis-1", "assignee": "billy"}])
    alerter.sweep([])
    alerter.sweep([])
    alerter.sweep([])
    assert len([p for p, _ in panes.sent if p == "p-billy"]) == 3


def test_past_the_handoff_line_tend_instructs_the_reset_not_food(tmp_path, monkeypatch):
    claims = []
    alerter, panes = _hauling_world(tmp_path, monkeypatch, claims=claims,
                                    context_k=650.0)
    assert alerter.sweep([]) == ["billy"]
    (_, msg), = [x for x in panes.sent if x[0] == "p-billy"]
    assert "HANDOFF" in msg and "650" in msg
    assert "aegis-9" not in msg and claims == [], "past the line, nothing is fed"




# --- the governor must gate this alerter too (aegis-yc864, second consumer) ------


def test_does_NOT_alert_when_the_floor_admits_NOTHING(tmp_path, monkeypatch):
    """A timer that says DISPATCH while `st go` refuses everything is worse than
    silence, because the refusal text offers "raise its priority" as the way out.

    Measured live: a P0-only floor with ZERO P0 beads board-wide, and this alerter
    pushing "72 dispatchable — DISPATCH" at the coordinator every five minutes.
    `dispatchable()` means open-and-unassigned; it does NOT mean "clears the
    floor". `gate_inputs` wraps that same call in `throttle()`; this alerter
    called the inner half directly, which is why its docstring's claim to reuse
    feed_check's computation EXACTLY was true and was the bug.
    """
    reg, panes = _world(tmp_path)
    monkeypatch.setattr("shantytown.feed_check.free_feedable_workers",
                        lambda *a, **k: ["kelly", "weaver"])
    # A governor that refuses every item — the P0-only floor with no P0s.
    monkeypatch.setattr("shantytown.feed_check.governor_admits",
                        lambda _root: (lambda item: "below the P0 floor"))
    a = IdleFleetAlerter(tmp_path, reg, panes, runtime=None,
                         bd_ready=lambda: READY, log=lambda m: None)
    a.sweep(list(reg.all().exact()))
    assert panes.sent == [], (
        "pushed DISPATCH at the coordinator while the governor refuses every "
        f"one of those beads: {panes.sent}")


def test_STILL_alerts_when_the_floor_admits_the_work(tmp_path, monkeypatch):
    """The positive control. Without it, the test above passes against an alerter
    that never pushes at all — which would be a worse bug, silently."""
    reg, panes = _world(tmp_path)
    monkeypatch.setattr("shantytown.feed_check.free_feedable_workers",
                        lambda *a, **k: ["kelly", "weaver"])
    monkeypatch.setattr("shantytown.feed_check.governor_admits",
                        lambda _root: (lambda item: ""))     # admits everything
    a = IdleFleetAlerter(tmp_path, reg, panes, runtime=None,
                         bd_ready=lambda: READY, log=lambda m: None)
    a.sweep(list(reg.all().exact()))
    assert panes.sent, "the alerter went silent even though the floor admits the work"
    assert "RULE ZERO" in panes.sent[0][1]


def test_assignment_after_idle_alert_rearms_the_workers_haul(tmp_path, monkeypatch):
    ready = [{"id": "work-1", "title": "first work"}]
    claims = []
    alerter, panes = _hauling_world(tmp_path, monkeypatch, ready=ready, claims=claims)
    alerter.sweep([])
    assert panes.sent[0][0] == "p-admin"
    ready[0]["assignee"] = "billy"
    assert alerter.sweep([]) == ["billy"]
    assert claims == ["work-1"]
    assert panes.sent[-1][0] == "p-billy"
    alerter.sweep([])
    assert claims == ["work-1", "work-1"], "idle wakes retry"


def test_next_item_rearms_even_when_busy_turn_falls_between_sweeps(tmp_path, monkeypatch):
    ready = [{"id": "work-1", "assignee": "billy"}]
    claims = []
    alerter, panes = _hauling_world(tmp_path, monkeypatch, ready=ready, claims=claims)
    alerter.sweep([])
    ready[:] = [{"id": "work-2", "assignee": "billy"}]
    # A new process reads the persisted dedup state; no BUSY scrape occurred.
    alerter, _ = _hauling_world(tmp_path, monkeypatch, ready=ready, claims=claims)
    alerter._panes = panes
    assert alerter.sweep([]) == ["billy"]
    assert claims == ["work-1", "work-2"]
    alerter.sweep([])
    assert len(panes.sent) == 3


def test_tend_haul_honours_stop_stamp_and_gaming_hold(tmp_path, monkeypatch, full_gaming_hold):
    from shantytown.stopped import FilesStops
    for kind in ("stopped", "gaming"):
        root = tmp_path / kind
        claims = []
        alerter, panes = _hauling_world(root, monkeypatch, claims=claims)
        if kind == "stopped":
            FilesStops(root / "stopped").record("billy", 1, reason="deliberate pause")
        else:
            full_gaming_hold(root)
        assert alerter.sweep([]) == []
        assert not claims and not panes.sent
        if kind == "stopped":
            FilesStops(root / "stopped").forget("billy")
        else:
            (root / "gaming" / "manual").unlink()
        assert alerter.sweep([]) == ["billy"], "hold must not spend delivery dedup"


def test_appending_behind_same_next_item_keeps_retrying_head(tmp_path, monkeypatch):
    ready = [{"id": "work-1", "assignee": "billy"}]
    claims = []
    alerter, panes = _hauling_world(tmp_path, monkeypatch, ready=ready, claims=claims)
    alerter.sweep([])
    ready.append({"id": "work-2", "assignee": "billy"})
    alerter.sweep([])
    assert claims == ["work-1", "work-1"] and len(panes.sent) == 2


def test_tend_haul_advance_delivers_and_logs_priority_advice(tmp_path, monkeypatch):
    alerter, panes = _hauling_world(tmp_path, monkeypatch, claims=[], ready=[
        {'id': 'low', 'priority': 2, 'assignee': 'billy'},
        {'id': 'high', 'priority': 1},
    ])
    logs = []
    alerter._log = logs.append
    assert alerter.sweep(alerter._reg.all().exact()) == ['billy']
    messages = [text for pane, text in panes.sent if pane == 'p-billy']
    assert any('high (P1)' in text for text in messages)
    assert any('high (P1)' in text for text in logs)


@pytest.mark.parametrize("role", ["worker", "lead"])
@pytest.mark.parametrize("delivery_fails", [False, True])
def test_claimed_claude_head_retries_after_failed_delivery(
        tmp_path, monkeypatch, role, delivery_fails):
    ready = [{"id": "work-1", "assignee": "billy"},
             {"id": "work-2", "assignee": "billy"}]
    active = []
    claims = []
    alerter, panes = _hauling_world(tmp_path, monkeypatch, ready=ready)
    alerter._bd_in_progress = lambda cwd: list(active)
    monkeypatch.setattr("shantytown.feed_check.idle_resumable_codex",
                        lambda *a, **kw: [])

    def claim(cwd, nid, **kw):
        claims.append(nid)
        row = next(row for row in ready if row['id'] == nid)
        ready.remove(row)
        active.append({**row, 'status': 'in_progress'})

    monkeypatch.setattr("shantytown.feed_check.bd_claim", claim)
    from dataclasses import replace
    from shantytown.tmux import PaneNotAgent
    alerter._reg._a["billy"] = replace(alerter._reg.get("billy"), role=role)
    original_send = panes.send
    if delivery_fails:
        panes.send = lambda *a: (_ for _ in ()).throw(PaneNotAgent("delivery failed"))
    assert alerter.sweep([]) == ([] if delivery_fails else ["billy"])
    # A fresh tend process must retain the head even when delivery failed.
    retry, _ = _hauling_world(tmp_path, monkeypatch, ready=ready)
    retry._reg = alerter._reg
    retry._bd_in_progress = alerter._bd_in_progress
    retry._panes = panes
    panes.send = original_send
    assert retry.sweep([]) == ['billy']
    assert claims == ['work-1']
    assert 'work-1' in panes.sent[-1][1]
    assert 'work-2' not in panes.sent[-1][1]
    assert json.loads((tmp_path / 'notify/idle_fleet_work.json').read_text()) == {
        'billy': 'work-1'}
    assert retry.sweep([]) == ['billy'], 'successful delivery is not a started turn'
    assert claims == ['work-1']


def test_unacked_serve_retries_same_active_work_next_tick(tmp_path, monkeypatch):
    clock = [100.0]
    monkeypatch.setattr('shantytown.feed_audit.time.time', lambda: clock[0])
    audit = FeedAudit(tmp_path)
    alerter, panes = _hauling_world(tmp_path, monkeypatch, claims=[], audit=audit)
    from dataclasses import replace
    alerter._reg._a['billy'] = replace(alerter._reg.get('billy'), harness='codex')
    alerter._turn_receipts = lambda: set()
    assert alerter.sweep([]) == ['billy']
    first = [r for r in audit.rows() if r['state'] == 'input_sent'][0]
    # A fresh supervisor must recover from durable receipts, even if its ordinary
    # idle head ledger was lost and the claimed item is now an active anchor.
    alerter.path.with_name('idle_fleet_work.json').unlink()
    alerter._bd_in_progress = lambda _: [dict(id='aegis-9', assignee='billy')]
    alerter._bd_ready = lambda: []
    clock[0] = 140.0
    assert alerter.sweep([]) == ['billy']
    sent = [r for r in audit.rows() if r['state'] == 'input_sent']
    assert len(sent) == 2
    assert sent[-1]['retry_of'] == first['serve_id']
    assert len([p for p, _ in panes.sent if p == 'p-billy']) == 2
    # The child receipt keeps its original serve link on timeout and on start.
    clock[0] = 180.0
    audit.reconcile_turn_starts(set())
    assert audit.rows()[-1]['retry_of'] == first['serve_id']
    audit.reconcile_turn_starts({(sent[-1]['serve_id'], 'billy')})
    assert audit.recoveries('w', page=lambda _: 'admin') == {}


@pytest.mark.parametrize("role", ["worker", "lead"])
def test_claude_deliveries_never_enter_codex_recovery(tmp_path, monkeypatch, role):
    from dataclasses import replace
    clock = [100.0]
    monkeypatch.setattr('shantytown.feed_audit.time.time', lambda: clock[0])
    audit = FeedAudit(tmp_path)
    alerter, panes = _hauling_world(tmp_path, monkeypatch, claims=[], audit=audit)
    alerter._reg._a['billy'] = replace(
        alerter._reg.get('billy'), role=role, harness='claude')
    alerter._turn_receipts = lambda: set()
    for now in (100.0, 140.0, 180.0, 220.0):
        clock[0] = now
        assert alerter.sweep([]) == ['billy']
    assert not any('START_UNACKNOWLEDGED' in text for _, text in panes.sent)
    assert not any(r['state'] == 'START_UNACKNOWLEDGED' for r in audit.rows())
    # Legacy false failures must also be ignored, rather than paging forever.
    for sid in ('old-1', 'old-2'):
        audit.record('old', leg='receipt', worker='billy', item='aegis-9',
                     serve_id=sid, state='START_UNACKNOWLEDGED')
    alerter.sweep([])
    assert not any('START_UNACKNOWLEDGED' in text for _, text in panes.sent)
    assert not any(r['state'] == 'unacked_paged' for r in audit.rows())


def test_ready_recovery_must_pass_operation_claim(tmp_path, monkeypatch):
    from dataclasses import replace
    from shantytown.feed_check import OperationClaimRefused
    audit = FeedAudit(tmp_path)
    ready = [dict(id='other', assignee='billy'), dict(id='retry', assignee='billy')]
    alerter, panes = _hauling_world(tmp_path, monkeypatch, ready=ready, audit=audit)
    alerter._reg._a['billy'] = replace(alerter._reg.get('billy'), harness='codex')
    audit.record('old', leg='receipt', worker='billy', item='retry',
                 serve_id='failed', state='START_UNACKNOWLEDGED')
    claims = []
    def refuse(cwd, nid, **kw):
        claims.append(nid)
        raise OperationClaimRefused('test refusal')
    monkeypatch.setattr('shantytown.feed_check.bd_claim', refuse)
    assert alerter.sweep([]) == []
    assert claims == ['retry']
    assert panes.sent == []
    assert any(r['leg'] == 'claim' and r['refused'] for r in audit.rows())


@pytest.mark.parametrize("item_state", ["closed", "reassigned", "unknown", "owned"])
def test_recovery_pages_unreadable_items_but_excludes_obsolete_work(tmp_path, monkeypatch, item_state):
    from dataclasses import replace
    audit = FeedAudit(tmp_path)
    alerter, panes = _hauling_world(tmp_path, monkeypatch, audit=audit)
    alerter._reg._a['billy'] = replace(alerter._reg.get('billy'), harness='codex')
    alerter._turn_receipts = lambda: set()
    # Paging must be filtered even if the worker is busy and cannot be re-fed.
    monkeypatch.setattr('shantytown.feed_check.free_feedable_workers', lambda *a, **k: [])
    for sid in ('s1', 's2'):
        audit.record('old', leg='receipt', worker='billy', item='work',
                     serve_id=sid, state='START_UNACKNOWLEDGED')
    reads = []
    def show(*args, **kwargs):
        reads.append(args[1])
        if item_state == 'unknown':
            raise RuntimeError('unavailable')
        return dict(status='closed' if item_state == 'closed' else 'in_progress',
                    assignee='someone-else' if item_state == 'reassigned' else 'billy')
    monkeypatch.setattr('shantytown.feed_check.bd_show', show)
    alerter.sweep([])
    pages = [text for _, text in panes.sent if 'START_UNACKNOWLEDGED' in text]
    assert reads == ['work']
    assert len(pages) == (1 if item_state in ('owned', 'unknown') else 0)
    if item_state == 'unknown':
        assert 'item work UNREADABLE' in pages[0]


def test_failed_plate_read_preserves_last_observation(tmp_path, monkeypatch):
    from shantytown import idle_work
    for stamp in (100, 800, 1100):
        idle_work.observe(tmp_path, {'worker': 'old'}, None, None,
                          push=None, log=None, now=stamp)
    path = tmp_path / 'notify/idle-work.json'
    previous = path.read_bytes()
    for stage in ('ready', 'active', 'lead'):
        alerter, _ = _hauling_world(tmp_path, monkeypatch, claims=[],
                                    audit=FeedAudit(tmp_path, window_id=stage))

        def timeout(*args, **kwargs):
            raise TimeoutError('incomplete plate')

        if stage == 'lead':
            monkeypatch.setattr('shantytown.feed_check.idle_haulable_leads', timeout)
        else:
            setattr(alerter, '_bd_' + ('ready' if stage == 'ready' else 'in_progress'), timeout)
        alerter.sweep([])
        assert path.read_bytes() == previous, stage
    retained = idle_work.metrics(tmp_path, now=2072)
    assert 'idle_ready_timestamp_seconds 1100\n' in retained
    assert 'idle_ready_over_15m 1\n' in retained


def _raise(exc):
    def fail(*args, **kwargs):
        raise exc
    return fail


@pytest.mark.parametrize('stage,reason,target,exc', [
    ('workers', 'timeout', 'shantytown.feed_check.free_feedable_workers', TimeoutError('slow')),
    ('anchors', 'partial', '_bd_in_progress', None),
    ('continuations', 'pane_unknown', 'shantytown.feed_check.idle_resumable_codex', None),
    ('leads', 'unreadable', 'shantytown.feed_check.idle_haulable_leads', OSError('gone')),
    ('ready', 'malformed', '_bd_ready', json.JSONDecodeError('bad', 'doc', 0)),
    ('admission', 'invalid', 'shantytown.feed_check.admitted_haul', ValueError('secret text')),
    ('publish', 'error', 'shantytown.idle_work.observe', RuntimeError('secret text')),
])
def test_census_failure_names_bounded_stage_and_keeps_last_complete_values(
        tmp_path, monkeypatch, stage, reason, target, exc):
    """Each kind of incomplete read keeps the last complete count and its source
    time, publishes a bounded stage and reason, and the next complete read
    replaces both. A stale nonzero count is never reset to zero by a failure."""
    from shantytown import idle_work
    from shantytown.answer import PartialAnswer
    from shantytown.feed_check import PaneUnknown
    exc = exc or (PartialAnswer('capped') if stage == 'anchors' else PaneUnknown('x'))
    clock = {'t': 100.0}
    # Not monkeypatch.undo(): that would also take the suite's guards away.
    with pytest.MonkeyPatch.context() as first:
        first.setattr(idle_work.time, 'time', lambda: clock['t'])
        for stamp in (100, 1100):
            idle_work.observe(tmp_path, {'worker': 'old'}, None, None,
                              push=None, log=None, now=stamp)
        path = tmp_path / 'notify/idle-work.json'
        previous = path.read_bytes()
        alerter, panes = _hauling_world(tmp_path, first)
        first.setattr('shantytown.feed_check.haul_governor_verdict', lambda *a: None)
        first.setattr('shantytown.feed_check.admitted_haul',
                      lambda candidates, *a, **k: candidates)
        real_observe = idle_work.observe
        if target.startswith('_'):
            setattr(alerter, target, _raise(exc))
        else:
            first.setattr(target, _raise(exc))
        failure = 'shantytown_crew_idle_ready_census_failure_timestamp_seconds'
        for now in (1200.0, 1100.0 + idle_work.MAX_GAP + 1):
            clock['t'] = now
            with pytest.raises(idle_work.CensusIncomplete) as raised:
                alerter.sweep([], census_only=True)
            assert (raised.value.stage, raised.value.reason) == (stage, reason)
            assert str(raised.value) == f'stage={stage} reason={reason}'
            idle_work.record_failure(tmp_path, raised.value.stage, raised.value.reason)
            assert path.read_bytes() == previous
            published = idle_work.metrics(tmp_path, now=now)
            assert 'idle_ready_timestamp_seconds 1100\n' in published
            assert 'idle_ready_over_15m 1\n' in published
            assert f'{failure}{{stage="{stage}",reason="{reason}"}} {now}\n' in published
            assert 'secret' not in published and 'Error' not in published
        assert 'coverage_seconds_24h' not in published  # stale past freshness
        assert panes.sent == []

    alerter, panes = _hauling_world(tmp_path, monkeypatch)
    monkeypatch.setattr('shantytown.feed_check.haul_governor_verdict', lambda *a: None)
    monkeypatch.setattr('shantytown.feed_check.admitted_haul',
                        lambda candidates, *a, **k: candidates)
    monkeypatch.setattr('shantytown.idle_work.observe', real_observe)
    clock['t'] = 3000.0
    monkeypatch.setattr(idle_work.time, 'time', lambda: clock['t'])
    assert alerter.sweep([], census_only=True) == []
    recovered = idle_work.metrics(tmp_path, now=3000.0)
    assert 'idle_ready_timestamp_seconds 3000.0\n' in recovered
    assert failure not in recovered
    assert not (tmp_path / 'notify/idle-work-failure.json').exists()
    assert panes.sent == []


def test_normal_sweep_records_bounded_failure_and_keeps_census(tmp_path, monkeypatch):
    from shantytown import idle_work
    idle_work.observe(tmp_path, {'worker': 'old'}, None, None, push=None, log=None, now=100)
    path = tmp_path / 'notify/idle-work.json'
    previous = path.read_bytes()
    alerter, _ = _hauling_world(tmp_path, monkeypatch, claims=[],
                                in_progress=TimeoutError('slow tracker'))
    alerter.sweep([])
    assert path.read_bytes() == previous
    row = json.loads((tmp_path / 'notify/idle-work-failure.json').read_text())
    assert (row['stage'], row['reason']) == ('anchors', 'timeout')


@pytest.mark.parametrize('row', [
    dict(stage='nowhere', reason='timeout', at=10),
    dict(stage='ready', reason='ValueError: text', at=10),
    dict(stage='ready', reason='timeout', at=2000),
    dict(stage='ready', reason='timeout', at=True),
])
def test_unbounded_failure_note_is_never_published(tmp_path, row):
    from shantytown import idle_work
    path = tmp_path / 'notify/idle-work-failure.json'
    path.parent.mkdir()
    path.write_text(json.dumps(row))
    assert idle_work.metrics(tmp_path, now=1000) == ''


def test_failure_older_than_last_complete_census_is_not_published(tmp_path):
    from shantytown import idle_work
    idle_work.record_failure(tmp_path, 'ready', 'timeout', now=50)
    idle_work.observe(tmp_path, {}, None, None, push=None, log=None, now=100)
    idle_work.record_failure(tmp_path, 'ready', 'timeout', now=90)  # late writer
    assert 'census_failure' not in idle_work.metrics(tmp_path, now=200)


def test_reason_codes_are_a_fixed_set():
    from shantytown import idle_work
    import subprocess
    from urllib.error import HTTPError
    assert idle_work.reason_code(subprocess.TimeoutExpired('sd', 1)) == 'timeout'
    assert idle_work.reason_code(HTTPError('u', 408, 'm', None, None)) == 'timeout'
    assert idle_work.reason_code(HTTPError('u', 500, 'm', None, None)) == 'unreadable'
    assert idle_work.reason_code(KeyError('k')) == 'malformed'
    assert idle_work.reason_code(Exception('anything')) == 'error'
    with pytest.raises(AssertionError):
        idle_work.CensusIncomplete('read', 'free text')


def test_freshness_tolerates_one_late_run_but_not_two():
    from shantytown import idle_work
    assert idle_work.MAX_GAP == 2 * 720 + 10
    # Observed complete-to-complete gaps with one late or failed run.
    for gap in (917, 1404):
        assert gap <= idle_work.MAX_GAP
    assert 3 * 720 > idle_work.MAX_GAP
