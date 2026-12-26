"""StalledAlerter — the PROGRESS-over-time detector (aegis-e01l).

An agent parked idle HOLDING an in_progress item, with no pane change, no item
change and no running shell for the whole threshold window, is STALLED — the
weaver case: hours at a prompt holding a bead whose blocker had resolved in a
comment it never re-read. These tests pin both directions (aegis-mt0r: a
detector that cannot produce a negative is not a detector), the once-per-episode
dedup, the re-arm on progress, and fail-open.
"""
from __future__ import annotations

import pytest

from shantytown.answer import Answer
from shantytown.ask_visibility import refuse_deferral
from shantytown.notify import StalledAlerter
from shantytown.protocols import Agent


class _Reg:
    def __init__(self, agents):
        self._a = {x.name: x for x in agents}

    def all(self):
        return Answer.complete_read(list(self._a.values()), how="test registry")

    def get(self, name):
        return self._a[name]


class _Panes:
    def __init__(self, screens, live=None):
        self.screens = screens
        self._live = set(live if live is not None else screens)
        self.sent = []

    def exists(self, pane):
        return pane in self._live

    def capture(self, pane, history=0, attrs=False):
        return self.screens.get(pane, "")

    def send(self, pane, text):
        self.sent.append((pane, text))


class _Runtime:
    def shows_ready_ui(self, screen):
        return "shift+tab" in screen

    def awaiting_answer(self, screen):
        return "Enter to select" in screen


IDLE = "❯ \n  ⏵⏵ bypass permissions on (shift+tab to cycle) · ← for agents"
IDLE_WITH_SHELL = IDLE + "\n  main · 2 shells · 120k tokens"
HELD = [{"id": "aegis-u140", "assignee": "beads_aegis/crew/weaver"}]
HELD_DECISION = [{"id": "aegis-w3bt.3", "assignee": "beads_aegis/crew/weaver",
                  "labels": ["bucket", "decision-operator"]}]


def _world(tmp_path, screen=IDLE, held=HELD):
    reg = _Reg([Agent(name="sattler", role="administrator", pane="p-admin"),
                Agent(name="weaver", role="worker", pane="p-weaver")])
    panes = _Panes({"p-admin": "", "p-weaver": screen})
    clock = {"t": 1000.0}
    mk = lambda: StalledAlerter(tmp_path, reg, panes, _Runtime(),
                                bd_in_progress=lambda: held,
                                threshold_min=15, now=lambda: clock["t"],
                                log=lambda m: None)
    return reg, panes, clock, mk


def test_threshold_reached_NUDGES_THE_AGENT_not_the_coordinator(tmp_path):
    """aegis-es1tt stage 1: the neglected anchor is remediated by nudging the
    AGENT holding it to close-or-release — NOT by first bothering the coordinator."""
    reg, panes, clock, mk = _world(tmp_path)
    assert mk().sweep(reg.all().exact()) == {"nudged": [], "escalated": []}   # episode starts
    clock["t"] += 16 * 60
    assert mk().sweep(reg.all().exact()) == {"nudged": ["weaver"], "escalated": []}
    (pane, msg), = panes.sent
    assert pane == "p-weaver"                    # the AGENT's pane, not p-admin
    assert "st work item close aegis-u140 --reason-file <reason>" in msg          # the exit, both ways...
    assert "st work defer aegis-u140" in msg          # ...close if done, structured DEFER if blocked
    assert "<kind>" in msg


def test_still_frozen_after_the_nudge_ESCALATES_to_the_coordinator(tmp_path):
    """Stage 2: the self-heal nudge went unanswered -> the coordinator is pushed."""
    reg, panes, clock, mk = _world(tmp_path)
    mk().sweep(reg.all().exact())
    clock["t"] += 16 * 60
    assert mk().sweep(reg.all().exact())["nudged"] == ["weaver"]     # nudged the agent
    clock["t"] += 16 * 60                                    # still frozen a window later
    assert mk().sweep(reg.all().exact()) == {"nudged": [], "escalated": ["weaver"]}
    assert panes.sent[0][0] == "p-weaver"        # first the agent
    assert panes.sent[1][0] == "p-admin"         # then the coordinator
    assert "NEGLECTED" in panes.sent[1][1]


def test_progress_after_the_nudge_PREVENTS_escalation(tmp_path):
    """The whole point: an agent that acts on the nudge is never escalated."""
    reg, panes, clock, mk = _world(tmp_path)
    mk().sweep(reg.all().exact())
    clock["t"] += 16 * 60
    assert mk().sweep(reg.all().exact())["nudged"] == ["weaver"]
    panes.screens["p-weaver"] = IDLE + "\n  (agent acted on the nudge)"  # progress
    clock["t"] += 16 * 60
    r = mk().sweep(reg.all().exact())
    assert r == {"nudged": [], "escalated": []}  # re-armed by progress, no escalation
    assert len(panes.sent) == 1                  # only the one nudge ever fired


def test_a_decision_labeled_anchor_is_NEVER_nudged(tmp_path):
    """Care note: a bead waiting on an owner decision (decision-operator)
    is correctly parked — telling its holder to 'close' is wrong. Leave it alone."""
    reg, panes, clock, mk = _world(tmp_path, held=HELD_DECISION)
    mk().sweep(reg.all().exact())
    clock["t"] += 60 * 60                         # an hour frozen
    assert mk().sweep(reg.all().exact()) == {"nudged": [], "escalated": []}
    assert panes.sent == []                       # never nudged, never escalated


ASKS = [
    {"labels": ["needs-operator"]},
    {"labels": ["desk"]},
    {"title": "ASK operator: approve the plan"},
    {"issue_type": "ask"},
    {"blocker_kind": "blocked:human"},
]


@pytest.mark.parametrize("fields", ASKS)
def test_an_ask_that_defer_refuses_is_never_nudged(tmp_path, fields):
    """The nudge named `st work defer`, which refuses every ask, so its holder
    had no way to comply and heard it again every window."""
    ask = {"id": "item-ask", "title": "Choose", "assignee": "weaver", **fields}
    with pytest.raises(ValueError):              # the remedy really is refused
        refuse_deferral(ask, {"status": "deferred"})
    reg, panes, clock, mk = _world(tmp_path, held=[ask])
    for _ in range(4):
        assert mk().sweep(reg.all().exact()) == {"nudged": [], "escalated": []}
        clock["t"] += 60 * 60
    assert panes.sent == []


@pytest.mark.parametrize("fields", ASKS)
def test_a_holder_of_an_ask_and_ordinary_work_hears_only_about_the_work(tmp_path, fields):
    ask = {"id": "item-ask", "title": "Choose", "assignee": "weaver", **fields}
    work = {"id": "item-work", "title": "Discuss ASK operator syntax",
            "assignee": "weaver", "issue_type": "task", "labels": ["desk-notes"]}
    refuse_deferral(work, {"status": "deferred"})  # ordinary: defer accepts it
    reg, panes, clock, mk = _world(tmp_path, held=[ask, work])
    mk().sweep(reg.all().exact())
    clock["t"] += 16 * 60
    assert mk().sweep(reg.all().exact())["nudged"] == ["weaver"]
    clock["t"] += 16 * 60
    assert mk().sweep(reg.all().exact())["escalated"] == ["weaver"]
    nudge, escalation = (text for _, text in panes.sent)
    assert "idle holding item-work with no progress" in nudge
    assert "st work defer item-work <kind> --reason-file <file>" in nudge
    assert "item-ask" not in nudge + escalation


def test_a_background_shell_does_not_suppress_idle_continuation(tmp_path):
    reg, panes, clock, mk = _world(tmp_path, screen=IDLE_WITH_SHELL)
    assert mk().sweep(reg.all().exact()) == {"nudged": [], "escalated": []}
    clock["t"] += 40 * 60
    assert mk().sweep(reg.all().exact()) == {"nudged": ["weaver"], "escalated": []}
    assert panes.sent[0][0] == "p-weaver"


def test_a_changing_pane_is_progress(tmp_path):
    reg, panes, clock, mk = _world(tmp_path)
    mk().sweep(reg.all().exact())
    clock["t"] += 16 * 60
    panes.screens["p-weaver"] = IDLE + "\n  new output line"
    assert mk().sweep(reg.all().exact()) == {"nudged": [], "escalated": []}  # fresh episode
    assert panes.sent == []


def test_holding_nothing_is_neglected_territory_not_stalled(tmp_path):
    reg, panes, clock, mk = _world(tmp_path, held=[])
    mk().sweep(reg.all().exact())
    clock["t"] += 60 * 60
    assert mk().sweep(reg.all().exact()) == {"nudged": [], "escalated": []}
    assert panes.sent == []


def test_bd_hiccup_fails_open(tmp_path):
    reg, panes, clock, _ = _world(tmp_path)
    def boom():
        raise RuntimeError("bd down")
    a = StalledAlerter(tmp_path, reg, panes, _Runtime(), bd_in_progress=boom,
                       threshold_min=15, now=lambda: 0, log=lambda m: None)
    assert a.sweep(reg.all().exact()) == {"nudged": [], "escalated": []} and panes.sent == []


def test_undelivered_escalation_does_not_burn_the_stage(tmp_path):
    """The nudge landed but the COORDINATOR pane is unreachable at escalation
    time -> do not advance the stage; retry next pass rather than lose the alert."""
    reg, panes, clock, mk = _world(tmp_path)
    mk().sweep(reg.all().exact())
    clock["t"] += 16 * 60
    assert mk().sweep(reg.all().exact())["nudged"] == ["weaver"]   # stage 1 delivered
    panes._live.discard("p-admin")                         # coordinator unreachable
    clock["t"] += 16 * 60
    assert mk().sweep(reg.all().exact()) == {"nudged": [], "escalated": []}  # not claimed
    panes._live.add("p-admin")
    assert mk().sweep(reg.all().exact()) == {"nudged": [], "escalated": ["weaver"]}  # retried


def _governed(tmp_path, priorities, verdict):
    held = [{"id": f"item-{i}", "assignee": "weaver", "priority": p, "dependency_count": 0}
            for i, p in enumerate(priorities)]
    reg, panes, clock, _ = _world(tmp_path, held=held)
    logs = []
    current = {"verdict": verdict}
    def make():
        return StalledAlerter(
            tmp_path, reg, panes, _Runtime(), bd_in_progress=lambda: held,
            threshold_min=15, now=lambda: clock["t"], log=logs.append,
            verdict_for=lambda card: current["verdict"])
    return reg, panes, clock, make, current, logs


def _p0_only(**kwargs):
    from shantytown.governor import Reading, Tier, Verdict
    tier = Tier(at=100, min_priority=0)
    return Verdict(Reading(), tier=tier, engaged=(tier,), **kwargs)


def test_governor_parked_anchor_never_nudged_or_escalated(tmp_path):
    reg, panes, clock, make, _, logs = _governed(tmp_path, [2], _p0_only())
    for _ in range(4):
        assert make().sweep(reg.all().exact()) == {"nudged": [], "escalated": []}
        clock["t"] += 3600
    assert panes.sent == []
    assert any("item-0 parked by governor" in line for line in logs)


def test_mixed_priorities_only_admitted_anchor_is_nudged(tmp_path):
    reg, panes, clock, make, _, logs = _governed(tmp_path, [2, 0], _p0_only())
    make().sweep(reg.all().exact())
    clock["t"] += 960
    assert make().sweep(reg.all().exact())["nudged"] == ["weaver"]
    assert "item-1" in panes.sent[0][1]
    assert "item-0" not in panes.sent[0][1]
    assert logs


def test_governor_engagement_clears_pending_escalation_and_relaxation_rearms(tmp_path):
    reg, panes, clock, make, current, _ = _governed(tmp_path, [2], None)
    make().sweep(reg.all().exact())
    clock["t"] += 960
    assert make().sweep(reg.all().exact())["nudged"] == ["weaver"]
    current["verdict"] = _p0_only()
    clock["t"] += 3600
    assert make().sweep(reg.all().exact())["escalated"] == []
    current["verdict"] = None
    assert make().sweep(reg.all().exact())["nudged"] == []
    clock["t"] += 960
    assert make().sweep(reg.all().exact())["nudged"] == ["weaver"]
    assert all(pane == "p-weaver" for pane, _ in panes.sent)


def test_floor_exempt_agent_is_still_monitored(tmp_path):
    reg, panes, clock, make, _, logs = _governed(
        tmp_path, [2], _p0_only(exempt=("weaver",)))
    make().sweep(reg.all().exact())
    clock["t"] += 960
    assert make().sweep(reg.all().exact())["nudged"] == ["weaver"]
    assert not logs


def test_open_blocker_silences_a_day_then_closed_rearms(tmp_path):
    edge = dict(id="upstream", dependency_type="blocks", status="in_progress")
    row = dict(id="held", assignee="weaver", dependencies=[edge])
    reg, panes, clock, mk = _world(tmp_path, held=[row])
    for _ in range(97):
        mk().sweep(reg.all().exact())
        clock["t"] += 15 * 60
    assert panes.sent == []
    edge["status"] = "closed"
    assert not mk().sweep(reg.all().exact())["nudged"]
    clock["t"] += 15 * 60
    assert mk().sweep(reg.all().exact())["nudged"] == ["weaver"]
    assert "CI, review or merge" in panes.sent[0][1]
    assert "dependency edge" in panes.sent[0][1]


def test_only_unblocked_work_is_named_at_both_stages(tmp_path):
    rows = [dict(id="waiting", assignee="weaver", open_blockers=["upstream"]),
            dict(id="free", assignee="weaver", dependencies=[
                dict(id="context", dependency_type=kind, status="open")
                for kind in ("parent-child", "related")])]
    reg, panes, clock, mk = _world(tmp_path, held=rows)
    for _ in range(3):
        mk().sweep(reg.all().exact())
        clock["t"] += 15 * 60
    assert len(panes.sent) == 2
    for _, message in panes.sent:
        assert "free" in message and "waiting" not in message


def test_detail_only_when_due_and_rechecked_before_escalation(tmp_path, monkeypatch):
    reads = []
    edge = dict(id="upstream", dependency_type="blocks", status="closed")

    def show(cwd, item, **kwargs):
        reads.append(item)
        return dict(id=item, dependencies=[edge])

    monkeypatch.setattr("shantytown.feed_check.bd_show", show)
    rows = [dict(id="held", assignee="weaver", dependency_count=1)]
    reg, panes, clock, mk = _world(tmp_path, held=rows)
    agents = reg.all().exact()
    mk().sweep(agents)
    clock["t"] += 899
    mk().sweep(agents)
    assert not reads
    clock["t"] += 1
    assert mk().sweep(agents)["nudged"]
    edge["status"] = "open"
    clock["t"] += 900
    assert not mk().sweep(agents)["escalated"]
    assert reads == ["held", "held"]
    assert len(panes.sent) == 1


@pytest.mark.parametrize("fields", [{}, {"unreadable_deps": 1, "open_blockers": []},
                                    {"dependencies": [{"id": "dep", "dependency_type": "blocks"}]}])
def test_unknown_dependency_logs_once_and_still_nudges(tmp_path, monkeypatch, fields):
    def fail(*args, **kwargs):
        raise TimeoutError("private details")

    monkeypatch.setattr("shantytown.feed_check.bd_show", fail)
    reg, panes, clock, mk = _world(tmp_path, held=[dict(id="held", assignee="weaver", **fields)])
    logs = []
    alert = mk()
    alert._log = logs.append
    alert.sweep(reg.all().exact())
    clock["t"] += 900
    assert alert.sweep(reg.all().exact())["nudged"]
    line, = logs
    assert "held" in line and "unreadable" in line and "private details" not in line


def test_escalation_only_names_items_in_original_nudge(tmp_path, monkeypatch):
    reads = []
    def show(cwd, item, **kwargs):
        reads.append(item)
        return dict(id=item, open_blockers=["dep"] if len(reads) == 1 else [])

    monkeypatch.setattr("shantytown.feed_check.bd_show", show)
    rows = [dict(id="formerly-gated", assignee="weaver"),
            dict(id="ordinary", assignee="weaver", dependency_count=0)]
    reg, panes, clock, mk = _world(tmp_path, held=rows)
    for _ in range(3):
        mk().sweep(reg.all().exact())
        clock["t"] += 900
    assert reads == ["formerly-gated", "formerly-gated"]
    assert len(panes.sent) == 2
    for _, msg in panes.sent:
        assert "ordinary" in msg and "formerly-gated" not in msg
