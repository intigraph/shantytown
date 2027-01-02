"""The periodic pass leaves an item alone while a job or a ticket holds it.

The stop-time haul asked the job ledger, the periodic pass did not. So the pass
woke an idle owner, again and again, for an item that a job was working on, and
every wake cost the owner a turn and one item of its session budget.
"""
import json
from types import SimpleNamespace

import pytest

from shantytown import (cli, dream, ephemeral, feed_check, idle_work, input_box, notify,
                        quiet_waits, refill)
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


def file_at_ledger(root, monkeypatch=None):
    ephemeral.ledger_dir(root).write_text("not a directory")


def file_at_queue(root, monkeypatch=None):
    ephemeral.ledger_dir(root).mkdir()
    ephemeral.queue_dir(root).write_text("not a directory")


def closed_ledger(root, monkeypatch):
    """A ledger the process may not list. Mode 0 does not stop root, so the
    refusal comes from the listing call itself."""
    ledger = ephemeral.ledger_dir(root)
    ledger.mkdir()
    real = type(ledger).iterdir

    def iterdir(path):
        if path == ledger:
            raise PermissionError(13, "Permission denied", str(path))
        return real(path)
    monkeypatch.setattr(type(ledger), "iterdir", iterdir)


UNLISTABLE = [
    pytest.param(file_at_ledger, id="file-at-ledger"),
    pytest.param(closed_ledger, id="ledger-closed"),
    pytest.param(file_at_queue, id="file-at-queue"),
]


def readable_again(root, monkeypatch):
    monkeypatch.undo()
    for path in (ephemeral.ledger_dir(root), ephemeral.queue_dir(root)):
        if path.is_file():
            path.unlink()


HOLDS = [
    pytest.param(lambda r: job(r, "launching"), id="job-launching"),
    pytest.param(job, id="job-live"),
    pytest.param(lambda r: job(r, "ending"), id="job-ending"),
    pytest.param(lambda r: job(r, job="review"), id="review-job"),
    pytest.param(lambda r: job(r, item="group", bound_members=["work"]), id="job-on-its-group"),
    pytest.param(ticket, id="ticket-queued"),
    pytest.param(lambda r: ticket(r, "claimed"), id="ticket-claimed"),
]
# Not served, like a held item, but nothing proves that its owner is free.
UNKNOWN = [
    pytest.param(lambda r: job(r, "exploded"), id="job-state-unknown"),
    pytest.param(lambda r: job(r, item=None, bound_members=["work"]), id="group-unreadable"),
]
FREE = [
    pytest.param(lambda r: None, id="no-record"),
    pytest.param(lambda r: job(r, "done"), id="job-done"),
    pytest.param(lambda r: job(r, item="another"), id="job-on-another-item"),
    pytest.param(truncated, id="record-names-no-item"),
]
# May the item be served?
CASES = ([pytest.param(*p.values, False, id=p.id) for p in HOLDS + UNKNOWN]
         + [pytest.param(*p.values, True, id=p.id) for p in FREE])
# Is its owner busy?
OWNERS = ([pytest.param(*p.values, False, id=p.id) for p in HOLDS]
          + [pytest.param(*p.values, True, id=p.id) for p in UNKNOWN + FREE])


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
        self.free = [OWNER]
        monkeypatch.setattr(feed_check, "free_feedable_workers", lambda *a, **k: self.free)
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


@pytest.mark.parametrize("record", HOLDS + UNKNOWN)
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


@pytest.mark.parametrize("record", UNLISTABLE)
@pytest.mark.parametrize("work", ["started", "assigned-ready", "none"])
def test_an_unlistable_ledger_serves_nothing_and_frees_nobody(tend, monkeypatch, record, work):
    tend.active = [started()] if work == "started" else []
    tend.ready = ([ready()] if work == "assigned-ready" else []) + [ready("new", assignee=None)]
    with pytest.MonkeyPatch.context() as broken:
        record(tend.root, broken)
        for _ in range(4):
            tend.sweep()
        assert not tend.claims and not tend.sent and not tend.pushed
        assert any("idle census UNKNOWN (stage=jobs" in line for line in tend.log)
        with pytest.raises(idle_work.CensusIncomplete) as raised:
            tend.sweep(census_only=True)
        assert (raised.value.stage, raised.value.reason) == ("jobs", "unreadable")
        assert not (tend.root / "notify/idle-work.json").exists()
        readable_again(tend.root, broken)
    tend.sweep()
    assert ["new work new" in text for text in tend.pushed] == [True] * (work == "none")
    if work == "assigned-ready":
        assert tend.claims == ["next"] and len(tend.sent) == 1


def test_an_unlistable_ledger_keeps_the_last_idle_count(codex):
    codex.active = [started()]
    codex.sweep()
    before = (codex.root / "notify/idle-work.json").read_bytes()
    file_at_ledger(codex.root)
    codex.sweep()
    assert (codex.root / "notify/idle-work.json").read_bytes() == before
    assert len(codex.sent) == 1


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


@pytest.mark.parametrize("record,busy", OWNERS)
@pytest.mark.parametrize("own", [started, ready])
def test_an_owner_of_held_items_only_is_offered_unowned_work(tend, own, record, busy):
    tend.active = [started()] if own is started else []
    tend.ready = ([ready("work")] if own is ready else []) + [ready("new", assignee=None)]
    record(tend.root)
    tend.sweep()
    assert ["new work new" in text for text in tend.pushed] == [True] * (not busy)


def test_a_bad_record_beside_good_ones_changes_only_its_own_item(tend):
    """Two owners: a job really holds one's item, the other's job is unreadable."""
    tend.active = [started(), started("odd", assignee="other")]
    tend.ready = [ready("new", assignee=None)]
    tend.free = [OWNER, "other"]
    job(tend.root)
    job(tend.root, "exploded", "odd", name="eph-task-abcdef")
    (ephemeral.ledger_dir(tend.root) / "eph-task-fedcba.json").write_text("{")
    tend.sweep()
    assert not tend.sent
    (alert,) = tend.pushed
    assert f"1 feedable worker(s) IDLE ({OWNER})" in alert


@pytest.mark.parametrize("own", [started, ready])
def test_a_recorded_ci_wait_changes_no_owner(tend, monkeypatch, own):
    """A ready item that waits for CI keeps its owner; a started one never did."""
    monkeypatch.setattr(quiet_waits, "ready", lambda rows, **k: [])
    tend.active = [started()] if own is started else []
    tend.ready = ([ready("work")] if own is ready else []) + [ready("new", assignee=None)]
    tend.sweep()
    assert not tend.sent and len(tend.pushed) == (own is started)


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


def stop_gate(root, *own):
    return feed_check.gate_inputs(
        root, None, None, None, admits=lambda item: "",
        queue_reader=lambda owners: ([ready("new", assignee=None)], list(own)))


@pytest.mark.parametrize("record,busy", OWNERS)
def test_the_stop_gate_sees_an_owner_of_held_items_as_free(
        tmp_path, monkeypatch, capsys, no_event_reads, record, busy):
    monkeypatch.setattr(feed_check, "free_feedable_workers", lambda *a, **k: [OWNER, "other"])
    monkeypatch.setattr(feed_check, "startable_here", lambda root, reg, rows: rows)
    record(tmp_path)
    free, _, _ = stop_gate(tmp_path, started())
    assert free == (["other"] if busy else [OWNER, "other"])
    # Named at most once, not once for each idle worker.
    assert capsys.readouterr().err.count("haul: work ") == (record not in
                                                            [p.values[0] for p in FREE])


@pytest.mark.parametrize("record", UNLISTABLE)
def test_the_stop_gate_offers_nothing_while_the_ledger_is_unlistable(
        tmp_path, monkeypatch, capsys, record):
    """It raises, as for every failed read: both callers then allow the stop and
    say why. An empty answer would read like a fleet with nothing to do."""
    monkeypatch.setattr(feed_check, "free_feedable_workers", lambda *a, **k: [OWNER, "other"])
    monkeypatch.setattr(feed_check, "startable_here", lambda root, reg, rows: rows)
    monkeypatch.setattr(feed_check, "governor_admits", lambda root: lambda item: "")
    with pytest.MonkeyPatch.context() as broken:
        record(tmp_path, broken)
        with pytest.raises(OSError):
            stop_gate(tmp_path, started())
        real = feed_check.gate_inputs
        broken.setattr(feed_check, "gate_inputs", lambda *a, **k: stop_gate(tmp_path, started())
                       if a[0] == tmp_path else real(*a, **k))
        assert feed_check.main([str(tmp_path)]) == 0
        said = capsys.readouterr()
        assert said.out == "" and "ALLOWING this stop" in said.err
        readable_again(tmp_path, broken)
    assert stop_gate(tmp_path, started())[0] == ["other"]


@pytest.mark.parametrize("record,busy", OWNERS)
def test_refill_gives_work_to_an_owner_of_held_items_only(
        tmp_path, monkeypatch, no_event_reads, record, busy):
    refiller, calls = feeder(tmp_path, monkeypatch, [open_row("new")], free=[OWNER],
                             active=[started()])
    record(tmp_path)
    refiller.sweep()
    assert calls == ([] if busy else [("new", OWNER)])


@pytest.mark.parametrize("record", UNLISTABLE)
@pytest.mark.parametrize("busy", [True, False])
def test_refill_hands_out_nothing_while_the_ledger_is_unlistable(
        tmp_path, monkeypatch, record, busy):
    refiller, calls = feeder(tmp_path, monkeypatch, [open_row("new")], free=[OWNER],
                             active=[started()] if busy else [])
    with pytest.MonkeyPatch.context() as broken:
        record(tmp_path, broken)
        assert refiller.sweep() == [] and calls == []
        state = json.loads((tmp_path / "refill/state.json").read_text())
        assert state["observation_error"] in ("NotADirectoryError", "PermissionError")
        assert "st_refill_observation_known 0" in refill.metrics(tmp_path, 1000)
        readable_again(tmp_path, broken)
    refiller.sweep()
    assert calls == ([] if busy else [("new", OWNER)])


def dream_idle(tmp_path, monkeypatch, record):
    """Whether the dream planner was told that the owner of a started item is idle."""
    args, cfg, cards, panes, _ = dream_world(monkeypatch, tmp_path, pct=10)
    monkeypatch.setattr(feed_check, "queue_state", lambda *a, **k:
                        ([], [started(assignee=cards[0].name)]))
    seen, real = [], dream.plan
    monkeypatch.setattr(dream, "plan", lambda policy, state, ready, candidates, **k:
                        seen.extend(candidates) or real(policy, state, ready, candidates, **k))
    record(tmp_path)
    cli._dream_sweep(args, cfg, cards, panes, force=True, dry_run=True)
    return [c["idle"] for c in seen]


@pytest.mark.parametrize("record,busy", OWNERS)
def test_a_dream_cycle_sees_an_owner_of_held_items_as_free(
        tmp_path, monkeypatch, no_event_reads, record, busy):
    assert dream_idle(tmp_path, monkeypatch, record) == [not busy]


@pytest.mark.parametrize("record", UNLISTABLE)
def test_a_dream_cycle_wakes_no_owner_while_the_ledger_is_unlistable(tmp_path, monkeypatch, record):
    assert dream_idle(tmp_path, monkeypatch, lambda root: record(root, monkeypatch)) == [False]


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


@pytest.mark.parametrize("record", UNLISTABLE)
def test_a_lead_stall_is_unknown_while_the_ledger_is_unlistable(tmp_path, record):
    reg, clock, pushed, mk = stalled_lead(
        tmp_path, ready=[dict(id="work", assignee=LEAD.name)])
    agents = reg.all().exact()
    mk().sweep(agents)
    clock["t"] += 16 * 60
    with pytest.MonkeyPatch.context() as broken:
        record(tmp_path, broken)
        assert mk().sweep(agents) == [] and pushed == []
        readable_again(tmp_path, broken)
    # The episode was kept, not restarted: the notice is late, never lost.
    assert mk().sweep(agents) == [LEAD.name] and len(pushed) == 1
