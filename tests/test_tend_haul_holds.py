"""The periodic pass leaves an item alone while a job or a ticket holds it.

The stop-time haul asked the job ledger, the periodic pass did not. So the pass
woke an idle owner, again and again, for an item that a job was working on, and
every wake cost the owner a turn and one item of its session budget.
"""
import json
from types import SimpleNamespace

import pytest

from shantytown import cli, dream, ephemeral, feed_check, input_box, notify, quiet_waits
from shantytown.protocols import Agent
from test_dream_cli import _wire as dream_world
from test_haul import WORKER, _Panes, _Reg, _haul_at
from test_idle_held_work import LEAD, _world as stalled_lead
from test_refill import feeder, row as open_row

OWNER = WORKER.name


def started(ident="work", **fields):
    return dict(id=ident, title="work " + ident, assignee=OWNER, status="in_progress",
                priority=1, labels=[]) | fields


def ready(ident="next", **fields):
    return started(ident, status="open", issue_type="task") | fields


def job(root, state="live", item="work", **fields):
    ephemeral.write(root, dict(name="eph-task-123456", item=item, job="task", state=state) | fields)


def ticket(root, state="queued", item="work", **fields):
    made = ephemeral.ticket_for(ephemeral.Request(job="task", item=item, **fields),
                                harness="codex", priority=None, requester=None,
                                now=1.0, token=lambda: "a" * 12)
    ephemeral.enqueue(root, dict(made, state=state))


def truncated(root):
    ephemeral.ledger_dir(root).mkdir(exist_ok=True)
    (ephemeral.ledger_dir(root) / "eph-task-123456.json").write_text('{"item": "wo')


def unlistable(root):
    ephemeral.ledger_dir(root).write_text("not a directory")


HOLDS = [
    pytest.param(lambda r: job(r, "launching"), id="job-launching"),
    pytest.param(job, id="job-live"),
    pytest.param(lambda r: job(r, "ending"), id="job-ending"),
    pytest.param(lambda r: job(r, job="review"), id="review-job"),
    pytest.param(lambda r: job(r, item="group", bound_members=["work"]), id="job-on-its-group"),
    pytest.param(ticket, id="ticket-queued"),
    pytest.param(lambda r: ticket(r, "claimed"), id="ticket-claimed"),
    pytest.param(lambda r: job(r, "exploded"), id="job-state-unknown"),
]
FREE = [
    pytest.param(lambda r: None, id="no-record"),
    pytest.param(lambda r: job(r, "done"), id="job-done"),
    pytest.param(lambda r: job(r, item="another"), id="job-on-another-item"),
    pytest.param(truncated, id="record-names-no-item"),
]
CASES = ([pytest.param(*p.values, False, id=p.id) for p in HOLDS]
         + [pytest.param(*p.values, True, id=p.id) for p in FREE])


class Tend:
    """One idle worker, and what each periodic pass sends, claims and records."""

    def __init__(self, root, monkeypatch, harness):
        self.root, self.active, self.ready = root, [], []
        self.sent, self.claims, self.pushed, self.log = [], [], [], []
        self.reg = _Reg([Agent(name="admin", role="administrator", pane="p-a"),
                         Agent(name=OWNER, role="worker", pane="p-b", harness=harness)])
        self.panes = _Panes({"p-a": "❯ ", "p-b": "❯ "})
        monkeypatch.setattr(notify, "push_to_own_pane", lambda reg, panes, name, text:
                            self.sent.append(text) or "p-b")
        monkeypatch.setattr(feed_check, "bd_cwd", lambda reg: None)
        monkeypatch.setattr(feed_check, "bd_claim", lambda cwd, item, **k: self.claims.append(item))
        monkeypatch.setattr(feed_check, "haul_hold_reason", lambda *a: "")
        monkeypatch.setattr(feed_check, "haul_governor_verdict", lambda *a: None)
        monkeypatch.setattr(feed_check, "governor_admits", lambda root: lambda item: "")
        monkeypatch.setattr(feed_check, "free_feedable_workers", lambda *a, **k: [OWNER])
        monkeypatch.setattr(feed_check, "idle_haulable_leads", lambda *a, **k: [])
        # The real function starts from hauls([], active); only its pane reads are cut.
        monkeypatch.setattr(feed_check, "idle_resumable_codex", lambda reg, panes, runtime, rows, **k:
                            sorted(feed_check.hauls([], rows)) if harness == "codex" else [])

    def sweep(self, **kwargs):
        return notify.IdleFleetAlerter(
            self.root, self.reg, self.panes, runtime=None, bd_ready=lambda: self.ready,
            bd_in_progress=lambda cwd: self.active, log=self.log.append,
            push=lambda reg, panes, text: self.pushed.append(text) or "admin",
            context_k=lambda worker: None,
            input_preflight=lambda worker: SimpleNamespace(verdict=input_box.EMPTY, detail=""),
        ).sweep(self.reg.all().exact(), **kwargs)

    def idle_with_work(self):
        return json.loads((self.root / "notify/idle-work.json").read_text())["agents"]


@pytest.fixture(params=["codex", "claude"])
def tend(request, tmp_path, monkeypatch):
    return Tend(tmp_path, monkeypatch, request.param)


@pytest.fixture
def codex(tmp_path, monkeypatch):
    return Tend(tmp_path, monkeypatch, "codex")


@pytest.mark.parametrize("record,served", CASES)
def test_a_started_item_is_resumed_only_when_nothing_holds_it(codex, record, served):
    codex.active = [started()]
    record(codex.root)
    codex.sweep()
    assert ["HAUL RESUME: work" in text for text in codex.sent] == [True] * served


@pytest.mark.parametrize("record,served", CASES)
def test_an_assigned_ready_item_is_served_only_when_nothing_holds_it(tend, record, served):
    tend.ready = [ready("work")]
    record(tend.root)
    tend.sweep()
    assert tend.claims == ["work"] * served
    assert len(tend.sent) == served


@pytest.mark.parametrize("record,served", CASES)
def test_both_triggers_give_the_same_answer(codex, monkeypatch, capsys, record, served):
    codex.active = [started()]
    record(codex.root)
    codex.sweep()
    _, block = _haul_at(monkeypatch, capsys, codex.root, in_progress=codex.active,
                        reg=_Reg([codex.reg.get(OWNER)]))
    assert bool(codex.sent) == (block is not None) == served


@pytest.mark.parametrize("record", HOLDS)
@pytest.mark.parametrize("first", [started, ready])
def test_the_free_item_behind_a_held_one_is_served(tend, record, first):
    tend.active = [started()] if first is started else []
    tend.ready = ([ready("work")] if first is ready else []) + [ready()]
    record(tend.root)
    tend.sweep()
    assert tend.claims == ["next"] and len(tend.sent) == 1


def test_an_item_held_after_it_was_served_is_not_served_again(codex):
    codex.active = [started()]
    codex.sweep()
    assert len(codex.sent) == 1
    job(codex.root)
    for _ in range(3):
        codex.sweep()
    assert len(codex.sent) == 1
    job(codex.root, "done")
    codex.sweep()
    assert len(codex.sent) == 2


def test_an_unlistable_ledger_serves_nothing(tend):
    tend.active, tend.ready = [started()], [ready()]
    unlistable(tend.root)
    tend.sweep()
    assert not tend.claims and not tend.sent
    assert any("next live job UNKNOWN" in line for line in tend.log)


def test_an_unreadable_record_is_named_and_counted_once_a_pass(codex):
    codex.active, codex.ready = [started()], [ready()]
    truncated(codex.root)
    codex.sweep()
    assert len([m for m in codex.log if "eph-task-123456.json unreadable" in m]) == 1
    assert "st_haul_ledger_unreadable_total 1" in feed_check.haul_metrics(codex.root)


def test_one_pass_takes_one_reading_of_the_ledger(codex, monkeypatch):
    """Two readings could disagree, and an item held in between was served."""
    codex.active, codex.ready = [started()], [ready()]
    reads, real = [], ephemeral.haul_holds
    monkeypatch.setattr(ephemeral, "haul_holds", lambda root: reads.append(root) or real(root))
    codex.sweep()
    assert reads == [codex.root]


@pytest.mark.parametrize("record", HOLDS)
def test_an_owner_of_held_items_only_is_not_idle_with_work(tend, record):
    tend.active, tend.ready = [started()], [ready("work2")]
    record(tend.root)
    ephemeral.write(tend.root, dict(name="eph-task-abcdef", item="work2", job="task", state="live"))
    for _ in range(4):
        tend.sweep()
    assert tend.idle_with_work() == {}
    assert tend.pushed == [] and tend.sent == []


@pytest.mark.parametrize("record,served", CASES)
def test_an_owner_of_held_items_only_is_offered_unowned_work(tend, record, served):
    tend.active = [started()]
    tend.ready = [ready("new", assignee=None)]
    record(tend.root)
    tend.sweep()
    assert ["new work new" in text for text in tend.pushed] == [True] * (not served)


@pytest.mark.parametrize("record,served", CASES)
def test_the_census_counts_no_held_item_and_writes_no_ledger_state(codex, record, served):
    codex.active = [started()]
    record(codex.root)
    codex.sweep(census_only=True)
    assert list(codex.idle_with_work()) == [OWNER] * served
    assert codex.sent == []
    # The census runs while a launch may own the ledger lock; counting takes it.
    assert not (ephemeral.ledger_dir(codex.root) / feed_check.HAUL_METRICS).exists()


# --- who is idle, for the callers that only ask that --------------------------

@pytest.fixture
def no_event_reads(monkeypatch):
    monkeypatch.setattr(quiet_waits, "ready", lambda *a, **k: pytest.fail("event read"))


@pytest.mark.parametrize("record,served", CASES)
def test_the_stop_gate_sees_an_owner_of_held_items_as_free(
        tmp_path, monkeypatch, capsys, no_event_reads, record, served):
    monkeypatch.setattr(feed_check, "free_feedable_workers", lambda *a, **k: [OWNER, "other"])
    monkeypatch.setattr(feed_check, "startable_here", lambda root, reg, rows: rows)
    record(tmp_path)
    free, _, _ = feed_check.gate_inputs(
        tmp_path, None, None, None, admits=lambda item: "",
        queue_reader=lambda owners: ([ready("new", assignee=None)], [started()]))
    assert free == (["other"] if served else [OWNER, "other"])
    # Named once, not once for each idle worker.
    assert capsys.readouterr().err.count("haul: work ") == (not served)


@pytest.mark.parametrize("record,served", CASES)
def test_refill_gives_work_to_an_owner_of_held_items_only(
        tmp_path, monkeypatch, no_event_reads, record, served):
    refiller, calls = feeder(tmp_path, monkeypatch, [open_row("new")], free=[OWNER],
                             active=[started()])
    record(tmp_path)
    refiller.sweep()
    assert calls == ([] if served else [("new", OWNER)])


@pytest.mark.parametrize("record,served", CASES)
def test_a_dream_cycle_sees_an_owner_of_held_items_as_free(
        tmp_path, monkeypatch, no_event_reads, record, served):
    args, cfg, cards, panes, _ = dream_world(monkeypatch, tmp_path, pct=10)
    monkeypatch.setattr(feed_check, "queue_state", lambda *a, **k:
                        ([], [started(assignee=cards[0].name)]))
    seen, real = [], dream.plan
    monkeypatch.setattr(dream, "plan", lambda policy, state, ready, candidates, **k:
                        seen.extend(candidates) or real(policy, state, ready, candidates, **k))
    record(tmp_path)
    cli._dream_sweep(args, cfg, cards, panes, force=True, dry_run=True)
    assert [c["idle"] for c in seen] == [not served]


@pytest.mark.parametrize("record,served", CASES)
def test_a_stalled_lead_is_not_raised_for_held_ready_work(tmp_path, record, served):
    reg, clock, pushed, mk = stalled_lead(
        tmp_path, ready=[dict(id="work", assignee=LEAD.name)])
    record(tmp_path)
    agents = reg.all().exact()
    mk().sweep(agents)
    clock["t"] += 16 * 60
    assert mk().sweep(agents) == [LEAD.name] * served
    assert len(pushed) == served
