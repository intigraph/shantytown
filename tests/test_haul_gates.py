"""A started item behind a waiting gate is not the haul's next work.

Gates were applied by the ready read, which only sees open items. A started item
skipped it, so the haul served one on every pass although its recheck was weeks
away, and each serve cost its owner a full turn.
"""
import json
from datetime import datetime, timezone

import pytest

from shantytown import feed_check, notify, plate_capacity, seeds_plate, stop_event
from shantytown.answer import Answer
from shantytown.protocols import Agent
from shantytown.sd import SdTracker
from test_haul import WORKER, _Panes, _Reg, _haul_at
from test_refill import feeder, row as open_row

OWNER = WORKER.name
NOW = datetime(2030, 1, 1, 12, tzinfo=timezone.utc)
FUTURE, DUE = "2030-01-15T00:00:00Z", "2030-01-01T11:59:59Z"


def ledger(recheck):
    return json.dumps(dict(
        version=1, blockers={}, managed_status=False, generation=0, events=[],
        gates=[dict(who="reviewer", reason="confirm the result", actor=OWNER,
                    created_at="2029-12-31T00:00:00Z", recheck_at=recheck)]))


def started(ident="work", gates=None, **fields):
    row = dict(id=ident, title="work " + ident, assignee=OWNER, status="in_progress",
               priority=1, labels=[], created_at="2029-12-01T00:00:00Z")
    return row | ({} if gates is None else {"external_blocker_state": gates}) | fields


ACTIVE, LAPSED, UNREADABLE = ledger(FUTURE), ledger(DUE), "{not json"
HELD = "haul: work left out: gate reviewer until 2030-01-15T00:00:00Z: confirm the result"
CASES = [
    pytest.param(ACTIVE, False, HELD, id="active"),
    pytest.param(LAPSED, True, None, id="lapsed"),
    pytest.param(UNREADABLE, False, "haul: work left out: gate state UNKNOWN (", id="unreadable"),
    pytest.param(None, True, None, id="no-gate"),
]


def check_log(lines, expected):
    left_out = [line for line in lines if "left out" in line]
    assert len(left_out) == (expected is not None), left_out
    assert expected is None or left_out[0].startswith(expected)


@pytest.fixture(autouse=True)
def clock(monkeypatch):
    monkeypatch.setattr(plate_capacity, "_utcnow", lambda: NOW)


@pytest.mark.parametrize("rooted", [True, False])
@pytest.mark.parametrize("gates,served,line", CASES)
def test_hauls_judges_the_gate_of_a_started_item(tmp_path, rooted, gates, served, line):
    log = []
    queues = feed_check.hauls([], [started(gates=gates)], log=log.append,
                              root=tmp_path if rooted else None)
    assert queues == ({OWNER: ["work"]} if served else {})
    check_log(log, line)


def test_the_item_returns_when_the_recheck_time_passes(tmp_path, monkeypatch):
    rows = [started(gates=ACTIVE)]
    assert feed_check.hauls([], rows, root=tmp_path, log=lambda m: None) == {}
    monkeypatch.setattr(plate_capacity, "_utcnow",
                        lambda: datetime(2030, 1, 15, 0, 0, 1, tzinfo=timezone.utc))
    assert feed_check.hauls([], rows, root=tmp_path, log=lambda m: None) == {OWNER: ["work"]}


def test_one_stop_names_a_gated_item_once(tmp_path):
    log = []
    available = feed_check.haul_filter(tmp_path, log.append)
    gated, other = started(gates=ACTIVE), started("other")
    assert available([gated, other]) == [other]
    assert available([gated]) == []
    check_log(log, HELD)


@pytest.mark.parametrize("gates,served,line", CASES)
def test_stop_resumes_only_an_ungated_anchor(tmp_path, monkeypatch, capsys, gates, served, line):
    codex = Agent(name=OWNER, role="worker", pane="p-b", harness="codex")
    lines, real = [], feed_check.haul_filter
    monkeypatch.setattr(feed_check, "haul_filter", lambda root, log: real(root, lines.append))
    _, block = _haul_at(monkeypatch, capsys, tmp_path, reg=_Reg([codex]),
                        in_progress=[started(gates=gates)])
    assert (block is not None and "HAUL RESUME: work" in block["reason"]) == served
    check_log(lines, line)


def test_stop_advances_past_a_gated_anchor_to_ready_work(tmp_path, monkeypatch, capsys):
    claims = []
    _haul_at(monkeypatch, capsys, tmp_path, in_progress=[started(gates=ACTIVE)],
             ready=[dict(id="next", title="next up", assignee=OWNER)], claims=claims)
    assert claims == ["next"]


def sweep(tmp_path, monkeypatch, active, *, harness):
    """One tend pass over an idle worker; (messages to the worker, log)."""
    reg = _Reg([Agent(name="admin", role="administrator", pane="p-a"),
                Agent(name=OWNER, role="worker", pane="p-b", harness=harness)])
    panes = _Panes({"p-a": "❯ ", "p-b": "❯ "})
    sent, log = [], []
    monkeypatch.setattr(notify, "push_to_own_pane",
                        lambda reg, panes, name, text: sent.append((name, text)) or "p-b")
    monkeypatch.setattr(feed_check, "bd_cwd", lambda reg: None)
    monkeypatch.setattr(feed_check, "haul_hold_reason", lambda *a: "")
    monkeypatch.setattr(feed_check, "free_feedable_workers", lambda *a, **k: [OWNER])
    monkeypatch.setattr(feed_check, "idle_haulable_leads", lambda *a, **k: [])
    # The real function starts from hauls([], active); only its pane reads are cut.
    monkeypatch.setattr(feed_check, "idle_resumable_codex", lambda reg, panes, runtime, rows, **k:
                        sorted(feed_check.hauls([], rows, log=log.append)))
    notify.IdleFleetAlerter(
        tmp_path, reg, panes, runtime=None, bd_ready=lambda: [], bd_in_progress=lambda cwd: active,
        push=lambda *a: None, context_k=lambda worker: None, log=log.append,
    ).sweep(reg.all().exact())
    return sent, log


@pytest.mark.parametrize("gates,served,line", CASES)
def test_tend_resumes_only_an_ungated_anchor(tmp_path, monkeypatch, gates, served, line):
    sent, log = sweep(tmp_path, monkeypatch, [started(gates=gates)], harness="codex")
    assert [name for name, text in sent if "HAUL RESUME: work" in text] == [OWNER] * served
    check_log(log, line)


@pytest.mark.parametrize("gates,served,line", CASES)
def test_a_worker_with_only_gated_items_is_free(tmp_path, monkeypatch, capsys, gates, served, line):
    monkeypatch.setattr(feed_check, "free_feedable_workers", lambda *a, **k: [OWNER])
    monkeypatch.setattr(feed_check, "startable_here", lambda root, reg, rows: rows)
    unowned = dict(id="new", title="new work", status="open", priority=1, issue_type="task")
    free, ready, _ = feed_check.gate_inputs(
        tmp_path, None, None, None, admits=lambda item: "",
        queue_reader=lambda owners: ([unowned], [started(gates=gates)]))
    assert free == ([] if served else [OWNER])
    assert ready == ([] if served else [("new", "new work")])
    check_log(capsys.readouterr().err.splitlines(), line)


@pytest.mark.parametrize("gates,served,line", CASES)
def test_refill_gives_work_to_a_worker_with_only_gated_items(
        tmp_path, monkeypatch, gates, served, line):
    refiller, calls = feeder(tmp_path, monkeypatch, [open_row("new")], free=[OWNER],
                             active=[started(gates=gates)])
    log = []
    refiller.log = log.append
    refiller.sweep()
    assert calls == ([] if served else [("new", OWNER)])
    check_log(log, line)


@pytest.fixture
def native(monkeypatch):
    """The Seeds projection over fixed rows; its readiness read drops gated ones silently."""
    from shantytown import haul_snapshot
    rows, reads = [], []
    tracker = SdTracker(quipu="http://example.test", prefix="test")
    monkeypatch.setattr(haul_snapshot, "read", lambda proof, owner, timeout, fetch: fetch())
    monkeypatch.setattr(tracker, "_use_remote_projection", lambda: True)
    monkeypatch.setattr(tracker, "prove_store", lambda: object())
    monkeypatch.setattr(tracker, "_bd", lambda *a: pytest.fail("per-item read"))

    def owner_rows(*a, **k):
        reads.append("rows")
        return Answer.complete_read(list(rows), how="fixture")

    def unblocked_ids(proof, asked, **k):
        reads.append("readiness")
        return {r["id"] for r in asked
                if r.get("external_blocker_state") in (None, LAPSED)}
    monkeypatch.setattr(seeds_plate, "owner_rows", owner_rows)
    monkeypatch.setattr(seeds_plate, "unblocked_ids", unblocked_ids)
    return tracker, rows, reads


@pytest.mark.parametrize("read", ["stop", "free-list"])
@pytest.mark.parametrize("gates,served,line", CASES)
def test_native_reads_name_the_gate_without_another_read(
        native, tmp_path, monkeypatch, capsys, read, gates, served, line):
    tracker, rows, reads = native
    rows += [started(gates=gates), started("other")]
    if read == "stop":
        active = stop_event._haul_active(OWNER, None, tmp_path, None, tracker=tracker)
    else:
        _, active = feed_check.queue_state(tmp_path, None, tracker, owners=[OWNER])
    assert {r["id"] for r in active} == {"other"} | ({"work"} if served else set())
    assert reads == ["rows", "readiness"]
    check_log(capsys.readouterr().err.splitlines(), line)


def test_the_tend_ready_read_leaves_the_log_line_to_the_sweep(native, capsys):
    tracker, rows, _ = native
    rows.append(started(gates=ACTIVE))
    assert tracker.tend_rows([OWNER]) == ([], [])
    check_log(capsys.readouterr().err.splitlines(), None)
