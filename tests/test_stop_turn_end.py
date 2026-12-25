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


def _ev(item, *, age_s=60.0, frm="lee", eid="ev-1", reason=None, rose=False):
    return StopEvent(id=eid, to="boss", frm=frm, reason=reason, rose=rose,
                     ts=NOW - age_s, item=item.id if item else None,
                     item_status=item.status if item else None)


def _quiet(events, held, *, free=0, roles=None):
    return sp.quiet_stops(None, _Reg(roles or {"lee": "lead"}), events, now=NOW,
                          plate=lambda who: held, spawnable=lambda: free)


# --- which items no job can do ------------------------------------------------

@pytest.mark.parametrize("labels,why", [
    (("no-repo",), "labelled no-repo"),
    (("lane:ops", "shantytown"), "names no repository"),
    (("repo:acme/tool",), ""),
    (("project:acme/tool",), ""),
    ((), ""),                       # labels not read: no evidence, old advice
])
def test_no_job_reason_reads_the_labels(labels, why):
    assert job_first.no_job_reason(WorkItem("x", labels=labels)) == why
    assert job_first.no_job_reason({"labels": list(labels)}) == why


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
    assert sp.quiet_turn_minutes() == 15.0      # directive_compliance idle-with-ready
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
