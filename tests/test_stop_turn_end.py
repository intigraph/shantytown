"""Stop events that pushed the administrator to a wrong action.

Measured on one host in one day: every turn a lead ended on its standing item
(labelled no-repo, never closes, no job can do it) blocked the administrator
with "start a job for ITEM", with the pool full each time, and listed the
lead's own idle worker for the administrator to feed. A queued ticket past the
240 minute notice time blocked a stop under "must not wait" and read as
"decide q-...", and tickets that would still have launched were cancelled.

Each check is shown saying no as well: the repository item with a free slot
still gets its start-a-job line, an old idle lead still blocks, a worker with
no local lead stays on the administrator's list, a risen event still blocks
and a ticket at the 24 h limit still drops.
"""
from __future__ import annotations

import json

import pytest

from shantytown import ephemeral as eph
from shantytown import job_first, stop_event as se, stop_policy as sp
from shantytown import workflow as wf
from shantytown.events import FilesEvents, StopEvent
from shantytown.files import FilesRegistry
from shantytown.protocols import Agent, WorkItem
from shantytown.tier import QUEUE_NOTICE, is_notice
from shantytown.tmux import NullPanes

NOW = 1_800_000_000.0
STANDING = WorkItem("ops-1", "keep the job pool full", "in_progress", "lee",
                    labels=("no-repo", "lane:ops"))
REPO_ITEM = WorkItem("x-1", "fix the parser", "in_progress", "lee",
                     labels=("repo:acme/tool",))


class _Reg:
    def __init__(self, roles):
        self.roles = roles

    def get(self, name):
        if name not in self.roles:
            raise LookupError(name)
        return Agent(name=name, role=self.roles[name], pane="p-" + name)


def _ev(item, *, age_s=60.0, frm="lee", eid="ev-1", reason=None, rose=False,
        context_k=None, detail=None):
    return StopEvent(id=eid, to="boss", frm=frm, reason=reason, rose=rose,
                     ts=NOW - age_s, item=item.id if item else None,
                     item_status=item.status if item else None,
                     context_k=context_k, detail=detail)


def _quiet(events, held, *, free=0, roles=None, shown=None, limit=15.0, waiting=()):
    return sp.quiet_stops(None, _Reg(roles or {"lee": "lead"}), events, now=NOW,
                          plate=lambda who: held, spawnable=lambda: free,
                          shown=shown or (lambda who: None), limit=limit,
                          waiting=waiting)[:2]


# --- which items no job can do ------------------------------------------------

@pytest.mark.parametrize("labels,why,lacks", [
    (("no-repo",), "labelled no-repo", False),
    # Unclassified (work_labels._repo_state): doable with --repo, not no-repo.
    (("lane:ops", "shantytown"), "", True),
    (("no-repo", "repo:acme/tool"), "", False),     # conflict: not exempt
    (("repo:acme/tool",), "", False),
    (("project:acme/tool",), "", False),
    ((), "", False),                # labels not read: no evidence, old advice
])
def test_no_job_reason_reads_the_labels(labels, why, lacks):
    assert job_first.no_job_reason(WorkItem("x", labels=labels)) == why
    assert job_first.no_job_reason({"labels": list(labels)}) == why
    assert job_first.lacks_repo_label(WorkItem("x", labels=labels)) is lacks


# --- point 1: a standing item is no reason to block -----------------------------

def test_a_lead_turn_end_on_a_no_repo_standing_item_with_a_full_pool_gives_no_block(
        tmp_path, monkeypatch):
    events = FilesEvents(tmp_path / "events")
    events.persist(to="boss", frm="lee", reason=None, rose=False,
                   item=STANDING.id, item_status=STANDING.status)
    monkeypatch.setattr(se, "_liveness", lambda *a, **k: "idle")
    monkeypatch.setattr(se, "_plate_reader", lambda *a, **k: lambda who: STANDING)
    monkeypatch.setattr(sp, "ephemeral_free_slots", lambda root: 0)   # pool full
    reg = _Reg({"boss": "administrator", "lee": "lead"})
    reg.all = lambda: None
    inp = sp.gather(tmp_path, "boss", reg=reg, panes=object(),
                    runtime=type("R", (), {"shows_ready_ui": lambda self, s: False})(),
                    events=events)
    verdict = sp.decide(inp)
    assert not verdict.block, verdict
    assert inp.pending == [] and events.pending("boss") == []   # consumed, no pile-up


def test_the_same_stop_on_a_repository_item_with_a_free_slot_still_starts_a_job(tmp_path):
    standing, quiet = _quiet([_ev(REPO_ITEM)], REPO_ITEM, free=1)
    assert standing == set() and quiet == {}
    inp = sp.Inputs(me="boss", role="administrator", pending=[_ev(REPO_ITEM)])
    verdict = sp.decide(inp)
    assert verdict.block and verdict.by == sp.BY_EVENTS
    turn = [wf.Candidate("lee", "lead", wf.AgentState.TURN_ENDED, item=REPO_ITEM)]
    assert "1. start a job for x-1, held by lee" in wf.prioritize(turn, pool=True).render()


def test_the_workflow_reports_a_standing_item_instead_of_starting_a_job():
    turn = [wf.Candidate("lee", "lead", wf.AgentState.TURN_ENDED, item=STANDING)]
    text = wf.prioritize(turn, pool=True).render()
    assert "start a job" not in text and "PRIORITIZE" not in text
    assert "lee on ops-1 (labelled no-repo)" in text and "information only" in text
    rose = [wf.Candidate("lee", "lead", wf.AgentState.TURN_ENDED, item=STANDING,
                         rose=True)]
    assert "1. decide lee" in wf.prioritize(rose, pool=True).render()


def test_a_standing_item_changed_since_the_stop_is_delivered():
    """The stop named another item: something changed, so it is news."""
    standing, quiet = _quiet([_ev(REPO_ITEM, age_s=3600)], STANDING)
    assert standing == set() and quiet == {}


# --- point 2: a lead between two turns ------------------------------------------

def test_a_young_lead_turn_end_waits_the_idle_minutes_then_blocks():
    assert sp.quiet_turn_minutes() == 15.0      # built-in idle-with-ready default
    young = _ev(REPO_ITEM, age_s=5 * 60)
    _, quiet = _quiet([young], REPO_ITEM, free=0)
    assert set(quiet) == {"ev-1"} and "under 15 min" in quiet["ev-1"]
    inp = sp.Inputs(me="boss", role="administrator", pending=[young], quiet=quiet)
    verdict = sp.decide(inp)
    assert not verdict.block and verdict.by == sp.BY_QUIET
    old = _ev(REPO_ITEM, age_s=16 * 60)
    assert _quiet([old], REPO_ITEM, free=0)[1] == {}
    assert sp.decide(sp.Inputs(me="boss", role="administrator", pending=[old])).block


def test_a_young_turn_end_is_delivered_when_its_plate_changed_or_it_is_no_lead():
    young = _ev(REPO_ITEM, age_s=60)
    assert _quiet([young], None)[1] == {}                      # plate emptied
    assert _quiet([young], REPO_ITEM, roles={"lee": "worker"})[1] == {}
    assert _quiet([_ev(REPO_ITEM, rose=True)], REPO_ITEM)[1] == {}


# --- point 3: a worker with a local lead is that lead's to feed ------------------

def _crew(tmp_path):
    root = tmp_path / ".shanty"
    (root / "crew").mkdir(parents=True)
    (root / "shantytown.toml").write_text("[ephemeral]\nmax_agents = 3\n")
    for name, card in {
            "boss": {"role": "administrator"},
            "lee": {"role": "lead", "reports_to": "boss"},
            "wo": {"role": "worker", "reports_to": "lee"},
            "solo": {"role": "worker", "reports_to": "boss"}}.items():
        (root / "crew" / f"{name}.json").write_text(json.dumps({**card, "pane": "p-" + name}))
    return root


def _drained(root, me, frm, capsys):
    events = FilesEvents(root / "events")
    events.persist(to=me, frm=frm, reason=None, rose=False)
    panes = NullPanes(live={"p-boss", "p-lee", "p-wo", "p-solo"})
    se._drain(events, me, FilesRegistry(root / "crew"), panes,
              plate=lambda who: None, root=root)
    return json.loads(capsys.readouterr().out)["reason"]


def test_a_worker_with_a_local_lead_is_listed_for_that_lead_only(tmp_path, capsys):
    root = _crew(tmp_path)
    admin = _drained(root, "boss", "lee", capsys)
    assert "assign lane work wo" not in admin
    assert "assign lane work solo" in admin          # no local lead: still the admin's
    lead = _drained(root, "lee", "wo", capsys)
    assert "assign lane work wo" in lead
    assert "solo" not in lead.split("PRIORITIZE")[-1]


# --- the queue notice -----------------------------------------------------------

def _ticket(root, item, priority, at, tid):
    t = {"id": f"q-{tid}", "job": "task", "item": item, "requester": "boss",
         "priority": priority, "enqueued_at": at, "state": eph.QUEUED}
    eph.enqueue(root, t)
    return t


def test_the_queue_notice_text_says_notice_and_names_the_place_and_the_real_limit(tmp_path):
    _ticket(tmp_path, "it-p0", 0, NOW, "a" * 12)
    _ticket(tmp_path, "it-p1", 1, NOW, "b" * 12)
    late = _ticket(tmp_path, "it-p2", 2, NOW - 5 * 3600, "c" * 12)
    comments, sent = [], []
    with eph.lock(tmp_path):
        eph.report_overdue(tmp_path, "boss", 240, NOW, persist_event=lambda **kw: sent.append(kw),
                           comment=lambda i, b: comments.append((i, b)))
    text = comments[0][1]
    assert comments[0][0] == "it-p2"
    assert "Notice only" in text and "keeps its place, #3 of 3 queued" in text
    assert "2 P0/P1 ticket(s) ahead of it" in text
    assert "until the 24h queue limit drops it" in text
    assert "only if the work is no longer wanted" in text and late["id"] in text
    assert "TTL" not in text
    assert sent[0]["reason"] == QUEUE_NOTICE and sent[0]["rose"] is False


@pytest.mark.parametrize("reason,rose", [(QUEUE_NOTICE, False),
                                         ("ephemeral-queue-ttl", True)])  # already queued
def test_a_ticket_past_the_notice_time_alone_does_not_block_a_stop(reason, rose):
    notice = _ev(None, frm="q-" + "c" * 12, reason=reason, rose=rose)
    assert is_notice(reason)
    inp = sp.Inputs(me="boss", role="administrator", pending=[notice])
    assert inp.urgent == [] and inp.deliverable == []
    assert not sp.decide(inp).block


def test_a_notice_rides_the_next_block_once_and_never_as_a_decision(tmp_path, capsys):
    root = _crew(tmp_path)
    events = FilesEvents(root / "events")
    events.persist(to="boss", frm="q-" + "c" * 12, reason=QUEUE_NOTICE, rose=False,
                   item="it-p2", detail="Queue notice: ticket q-c keeps its place")
    text = _drained(root, "boss", "lee", capsys)
    assert "Notices — information only" in text and "keeps its place" in text
    assert "decide q-" not in text and "1 agent(s) stopped" in text
    assert events.pending("boss") == []                       # shown once


def test_events_that_must_not_wait_still_block():
    lost = _ev(None, frm="eph-task-abc123", reason="ephemeral-launch-lost", rose=True)
    verdict = sp.decide(sp.Inputs(me="boss", role="administrator", pending=[lost]))
    assert verdict.block and verdict.by == sp.BY_URGENT


def test_a_ticket_at_the_24h_limit_still_drops_and_is_reported(tmp_path):
    t = _ticket(tmp_path, "it-old", 0, NOW, "d" * 12)
    claimed, notes = eph.claim_next(tmp_path, cap=0, now=NOW + eph.QUEUE_TTL_S,
                                    item_state=lambda i: pytest.fail("expired first"))
    assert claimed is None and eph.tickets(tmp_path) == []
    assert "queue age limit: waited 24h without launching" in notes[0]
    assert eph.dropped(tmp_path, NOW + eph.QUEUE_TTL_S)[0]["id"] == t["id"]


# --- review fixes ---------------------------------------------------------------

UNLABELLED = WorkItem("u-1", "tidy the docs", "in_progress", "lee", labels=("lane:ops",))


def test_an_unlabelled_item_is_shown_once_per_state_and_never_consumed(tmp_path):
    """Only no-repo is consumed. An item that merely lacks a repository label
    is shown the first time, not the second, and again when its state changes."""
    ledger = sp.UnlabelledLedger(tmp_path)
    reg = _Reg({"lee": "worker"})

    def stops(held, eid):
        return sp.quiet_stops(tmp_path, reg, [_ev(held, eid=eid)], now=NOW,
                              plate=lambda who: held, spawnable=lambda: 0)

    standing, quiet, shown = stops(UNLABELLED, "ev-1")
    assert standing == set() and quiet == {}                  # first time: shown
    assert shown == {"ev-1": ("lee", "u-1|in_progress")}
    inp = sp.Inputs(me="boss", role="administrator", pending=[_ev(UNLABELLED)],
                    unlabelled=shown)
    verdict = sp.decide(inp)
    assert verdict.block
    sp.record_unlabelled(tmp_path, inp, verdict)
    standing, quiet, shown = stops(UNLABELLED, "ev-2")
    assert standing == set() and shown == {}                  # never consumed
    assert "lacks a repository label" in quiet["ev-2"]        # second time: quiet
    blocked = WorkItem("u-1", "tidy the docs", "blocked", "lee", labels=("lane:ops",))
    standing, quiet, shown = stops(blocked, "ev-3")
    assert quiet == {} and shown == {"ev-3": ("lee", "u-1|blocked")}   # state changed


def test_an_allowed_stop_does_not_mark_an_unlabelled_item_shown(tmp_path):
    inp = sp.Inputs(me="boss", role="administrator", unlabelled={"e": ("lee", "u-1|x")})
    sp.record_unlabelled(tmp_path, inp, sp.Verdict(False, "", sp.BY_NOTHING))
    assert sp.UnlabelledLedger(tmp_path).last("lee") is None


def test_the_drain_says_an_unlabelled_item_lacks_a_repository_label(tmp_path, capsys):
    root = _crew(tmp_path)
    events = FilesEvents(root / "events")
    events.persist(to="boss", frm="lee", reason=None, rose=False,
                   item="u-1", item_status="in_progress")
    se._drain(events, "boss", FilesRegistry(root / "crew"),
              NullPanes(live={"p-boss", "p-lee"}), plate=lambda who: UNLABELLED, root=root)
    text = json.loads(capsys.readouterr().out)["reason"]
    assert "u-1 lacks a repository label" in text
    assert "idle on its standing item" not in text


def test_the_quiet_time_is_read_from_the_deployment_configuration(tmp_path):
    (tmp_path / "shantytown.toml").write_text(
        '[directives.idle]\ncheck = "idle-with-ready:idle_minutes=30"\n')
    assert sp.quiet_turn_minutes(tmp_path) == 30.0
    reg = _Reg({"lee": "lead"})
    twenty = _ev(REPO_ITEM, age_s=20 * 60)
    _, quiet, _ = sp.quiet_stops(tmp_path, reg, [twenty], now=NOW,
                                 plate=lambda who: REPO_ITEM, spawnable=lambda: 0)
    assert set(quiet) == {"ev-1"} and "under 30 min" in quiet["ev-1"]
    assert sp.quiet_turn_minutes(tmp_path / "none") == 15.0   # nothing bound


class _Runtime:
    def shows_ready_ui(self, s):
        return False


def _wake(root, now, sent, *, delivered=True, held=REPO_ITEM):
    def push(reg, panes, text):
        sent.append(text)
        return "boss" if delivered else None
    return sp.QuietStopWake(root, FilesRegistry(root / "crew"), NullPanes(), _Runtime(),
                            push=push, now=now, log=lambda m: None,
                            plate=lambda who: held, spawnable=lambda: 0).sweep()


def test_tend_wakes_the_administrator_once_for_a_quiet_turn_end_past_its_time(
        tmp_path, monkeypatch):
    root = _crew(tmp_path)
    monkeypatch.setattr(se, "_liveness", lambda *a, **k: "idle")
    ev = FilesEvents(root / "events").persist(
        to="boss", frm="lee", reason=None, rose=False,
        item=REPO_ITEM.id, item_status=REPO_ITEM.status)
    ts = FilesEvents(root / "events").pending("boss")[0].ts
    sent = []
    assert _wake(root, ts + 5 * 60, sent) == [] and sent == []        # still quiet
    assert _wake(root, ts + 16 * 60, sent, delivered=False) == []     # push failed
    assert len(sent) == 1
    woke = _wake(root, ts + 16 * 60, sent)                            # retried
    assert len(woke) == 1 and len(sent) == 2 and "lee" in sent[-1]
    assert _wake(root, ts + 21 * 60, sent) == [] and len(sent) == 2   # once per event
    assert FilesEvents(root / "events").pending("boss")             # never consumed
    del ev


def test_tend_does_not_wake_a_busy_administrator(tmp_path, monkeypatch):
    root = _crew(tmp_path)
    monkeypatch.setattr(se, "_liveness", lambda *a, **k: "busy")
    FilesEvents(root / "events").persist(to="boss", frm="lee", reason=None, rose=False,
                                         item=REPO_ITEM.id, item_status=REPO_ITEM.status)
    ts = FilesEvents(root / "events").pending("boss")[0].ts
    sent = []
    assert _wake(root, ts + 16 * 60, sent) == [] and sent == []


def test_a_worker_whose_lead_is_down_stays_on_the_administrators_list(tmp_path, capsys):
    root = _crew(tmp_path)
    events = FilesEvents(root / "events")
    events.persist(to="boss", frm="solo", reason=None, rose=False)
    se._drain(events, "boss", FilesRegistry(root / "crew"),
              NullPanes(live={"p-boss", "p-wo", "p-solo"}),      # lee has no live pane
              plate=lambda who: None, root=root)
    text = json.loads(capsys.readouterr().out)["reason"]
    assert "assign lane work wo" in text


def _gather(tmp_path, monkeypatch, plate):
    events = FilesEvents(tmp_path / "events")
    events.persist(to="boss", frm="lee", reason=None, rose=False,
                   item=REPO_ITEM.id, item_status=REPO_ITEM.status)
    monkeypatch.setattr(se, "_liveness", lambda *a, **k: "idle")
    monkeypatch.setattr(se, "_plate_reader", lambda *a, **k: plate)
    monkeypatch.setattr(sp, "ephemeral_free_slots", lambda root: 0)
    reg = _Reg({"boss": "administrator", "lee": "lead"})
    reg.all = lambda: None
    return sp.gather(tmp_path, "boss", reg=reg, panes=object(), runtime=_Runtime(),
                     events=events)


def _unreadable(who):
    raise OSError("tracker down")


def test_a_failing_plate_read_in_quiet_stops_ends_in_a_block(tmp_path, monkeypatch):
    inp = _gather(tmp_path, monkeypatch, _unreadable)
    assert inp.quiet == {} and len(inp.pending) == 1
    verdict = sp.decide(inp)
    assert verdict.block and verdict.by == sp.BY_EVENTS
    # The control: the same young turn end with a readable plate is quiet.
    good = _gather(tmp_path / "ok", monkeypatch, lambda who: REPO_ITEM)
    assert not sp.decide(good).block


def test_a_quiet_stops_that_raises_ends_in_a_block(tmp_path, monkeypatch):
    def boom(*a, **k):
        raise RuntimeError("read failed")
    monkeypatch.setattr(sp, "quiet_stops", boom)
    inp = _gather(tmp_path, monkeypatch, lambda who: REPO_ITEM)
    assert sp.decide(inp).block


def test_an_unreadable_pool_in_quiet_stops_delivers(tmp_path):
    def spawnable():
        raise RuntimeError("ephemeral queue unreadable")
    reg = _Reg({"lee": "lead"})
    _, quiet, _ = sp.quiet_stops(tmp_path, reg, [_ev(REPO_ITEM)], now=NOW,
                                 plate=lambda who: REPO_ITEM, spawnable=spawnable,
                                 shown=lambda who: None, limit=15.0)
    assert quiet == {}


# --- an event that carries more than a turn end is never quiet --------------------

BLOCKED_INTENT = ("Stop intent (Jev inferred, as of stop): blocked; lead: resolve "
                  "the named blocker")


@pytest.mark.parametrize("held", [STANDING, REPO_ITEM])
@pytest.mark.parametrize("carry", [
    {"context_k": 450.0},                 # past the 400k cycle threshold
    {"detail": BLOCKED_INTENT},           # Jev says the author is blocked
])
def test_a_stop_that_carries_more_is_delivered_not_consumed_or_held(held, carry):
    """Measured in review: both were consumed on a standing item, for good."""
    standing, quiet = _quiet([_ev(held, **carry)], held)
    assert standing == set() and quiet == {}
    # The control: the same stop without what it carries is consumed or held.
    assert _quiet([_ev(held)], held) != (set(), {})
    # Under the threshold it is still an ordinary turn end.
    assert _quiet([_ev(held, context_k=399.0)], held) != (set(), {})


@pytest.mark.parametrize("held", [STANDING, REPO_ITEM])
def test_a_stop_whose_pane_waits_on_a_question_is_delivered_at_once(held):
    standing, quiet = _quiet([_ev(held)], held, waiting={"lee"})
    assert standing == set() and quiet == {}
    assert _quiet([_ev(held)], held, waiting={"other"}) != (set(), {})


def test_an_unlabelled_item_already_shown_is_delivered_when_the_stop_carries_more():
    unlabelled = WorkItem("u-1", "tidy", "in_progress", "lee", labels=("lane:ops",))
    shown = lambda who: "u-1|in_progress"   # noqa: E731
    assert _quiet([_ev(unlabelled)], unlabelled, shown=shown)[1]
    assert _quiet([_ev(unlabelled, context_k=450.0)], unlabelled, shown=shown)[1] == {}


def _gather_verdict(tmp_path, monkeypatch, verdict):
    events = FilesEvents(tmp_path / "events")
    events.persist(to="boss", frm="lee", reason=None, rose=False,
                   item=STANDING.id, item_status=STANDING.status)

    def liveness(reg, panes, ready, name, *a, **k):
        if verdict == "raise" and name == "lee":
            raise RuntimeError("pane unreadable")
        return verdict if name == "lee" else "idle"
    monkeypatch.setattr(se, "_liveness", liveness)
    monkeypatch.setattr(se, "_plate_reader", lambda *a, **k: lambda who: STANDING)
    monkeypatch.setattr(sp, "ephemeral_free_slots", lambda root: 0)
    reg = _Reg({"boss": "administrator", "lee": "lead"})
    reg.all = lambda: None
    inp = sp.gather(tmp_path, "boss", reg=reg, panes=object(), runtime=_Runtime(),
                    events=events)
    return inp, events


@pytest.mark.parametrize("verdict", ["waiting", "raise"])
def test_a_standing_stop_from_a_waiting_or_unread_pane_blocks_and_is_kept(
        tmp_path, monkeypatch, verdict):
    inp, events = _gather_verdict(tmp_path, monkeypatch, verdict)
    assert len(inp.pending) == 1 and len(events.pending("boss")) == 1
    assert sp.decide(inp).block
    # The control: an idle pane on the same standing item is consumed.
    idle, kept = _gather_verdict(tmp_path / "idle", monkeypatch, "idle")
    assert idle.pending == [] and kept.pending("boss") == []
