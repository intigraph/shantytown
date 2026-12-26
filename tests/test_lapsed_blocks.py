from datetime import datetime, timedelta, timezone
import json
import os
import shutil
import subprocess
import time
from types import SimpleNamespace

import pytest

from shantytown import lapsed_blocks as lapse, ranking_check
from shantytown.answer import Answer
from shantytown.overdue import OverdueAlerter
from shantytown.protocols import Agent
from shantytown.sd import SdTracker
from shantytown.unlock_reader import UnlockReader


def crew(up):
    cards = {n: Agent(name=n, pane=n, role=r) for n, r in
             (("bob", "worker"), ("admin", "administrator"))}
    return (SimpleNamespace(get=cards.__getitem__, all=lambda: Answer.complete_read(
        list(cards.values()), how="fixture")), SimpleNamespace(exists=lambda n: up or n == "admin"))


def sweep(root, tracker, up, sent, *, read=None):
    reg, panes = crew(up)
    reader = UnlockReader(tracker, root, registry=reg, panes=panes)
    return OverdueAlerter(root, reg, read=read or (lambda: Answer.complete_read([], how="fixture")),
                          deliver=lambda *args: sent.append(args) or "receipt-1",
                          events=reader.events, ack=reader.ack, log=print).sweep()


@pytest.mark.parametrize("up", [False, True])
def test_lapse_replay_and_ranking(tmp_path, up):
    tracker = SdTracker(store=str(tmp_path / "fixture"))
    event = dict(issue_id="lab-1", event_id="seeds:unlock:lab-1:1", ready_generation=1,
                 receipt=None, observed_at="2026-01-01T12:00:00Z", assignee="bob")
    row = dict(id="lab-1", assignee="bob", status="blocked", priority=1,
               gates=dict(status="exact", gates=[dict(state="lapsed", recheck_at=event["observed_at"])]))
    calls = []

    def run(*args):
        calls.append(args)
        assert args == ("show", "lab-1", "--json")
        return subprocess.CompletedProcess(args, 0, json.dumps([row]))
    tracker._bd = run
    tracker._blocker_result = lambda verb, *args: dict(changed=[], events=[event], event=event, tx=1)
    sent = []
    assert sweep(tmp_path, tracker, up, sent) == ["bob" if up else "admin"]
    assert sweep(tmp_path, tracker, up, sent) == []
    assert len(sent) == 1 and "1 lapsed blocks" in sent[0][2]
    assert "on your plate" in lapse.digest(tmp_path, owner="bob", stop=True)[0]
    assert not lapse.digest(tmp_path, owner="bob", stop=True)[0]
    assert not lapse.digest(tmp_path, owner="other")[0]
    text, _, urgent = ranking_check.report(tmp_path, [], [], *crew(False), counts_reader=lambda _: "counts")
    assert urgent and "Needs live owner — lab-1" in text and "P0/P1 re-check blocker" in text
    with pytest.raises(ValueError, match="future"):
        lapse.recheck(tmp_path, tracker, "lab-1", "still-blocked", who="human", reason="waiting")
    assert len(calls) == 2
    row["gates"]["gates"][0]["state"] = "active"
    with pytest.raises(ValueError, match="matching"):
        lapse.recheck(tmp_path, tracker, "lab-1", "unblocked")
    row.update(status="open", gates=dict(status="exact", gates=[]))
    event.update(ready_generation=2, event_id="seeds:unlock:lab-1:2")
    assert sweep(tmp_path, tracker, True, sent) == ["bob"]
    assert "1 unlocked" in sent[-1][2] and lapse.digest(tmp_path) == ("", False)


@pytest.mark.skipif(not shutil.which("sd"), reason="requires Seeds CLI")
@pytest.mark.parametrize("due_available", [False, True])
@pytest.mark.parametrize("reopened", [False, True])
def test_natural_lapse_local_seeds(tmp_path, due_available, reopened):
    def due_rows():
        if due_available:
            return Answer.complete_read([], how="fixture")
        return Answer.capped([], how="fixture", caveat="due projection UNKNOWN")

    tracker = SdTracker(store=str(tmp_path / "test.db"))

    def run(*args):
        return subprocess.run(["sd", *args], cwd=tmp_path,
                              env={"HOME": str(tmp_path), "PATH": os.environ["PATH"]},
                              capture_output=True, text=True, check=True)
    tracker._bd = run
    run("init", "--prefix", "lab")
    key = json.loads(run("create", "test lapse", "--assignee", "bob", "--priority", "1", "--json").stdout)["id"]
    sent = []
    for outcome in ("still-blocked", "unblocked"):
        deadline = datetime.now(timezone.utc).replace(microsecond=0) + timedelta(seconds=2)
        if not sent:
            run("blockers", "gate", key, "--who", "human", "--reason", "answer",
                "--recheck-at", deadline.isoformat())
        time.sleep(max(0, deadline.timestamp() - time.time()) + 0.2)
        if reopened:
            tracker.reconcile_blockers()
            event, = tracker.unlock_events().exact()
            run("update", key, "--status", "open")
            assert sweep(tmp_path, tracker, True, sent, read=due_rows) == ["bob"]
            assert "1 unlocked" in sent[0][2]
            assert tracker.unlock_receipt(key, event["episode"]) == "receipt-1"
            assert not tracker.unlock_events().exact()
            assert sweep(tmp_path, tracker, True, sent) == [] and len(sent) == 1
            assert not lapse.digest(tmp_path)[0]
            return
        assert sweep(tmp_path, tracker, True, sent, read=due_rows) == ["bob"]
        ledger = tmp_path / "notify" / "lapsed-blocks.json"
        assert list(json.loads(ledger.read_text())) == [key]
        assert sweep(tmp_path, tracker, True, sent) == []
        assert "1 lapsed blocks" in sent[-1][2] and key in lapse.digest(tmp_path)[0]
        if outcome == "still-blocked":
            future = datetime.now(timezone.utc).replace(microsecond=0) + timedelta(seconds=2)
            lapse.recheck(tmp_path, tracker, key, outcome, who="human", reason="next",
                          recheck_at=future.isoformat())
        else:
            lapse.recheck(tmp_path, tracker, key, outcome)
        assert lapse.digest(tmp_path) == ("", False)
    assert len(sent) == 2


def test_failed_due_read_preserves_unrelated_receipts(tmp_path):
    reg, _ = crew(True)

    def unavailable():
        raise TimeoutError

    event = dict(kind="unlock", id="lab-1", episode="seeds:unlock:lab-1:1",
                 recipient="bob", lapsed=True)
    sent = []
    alerter = OverdueAlerter(
        tmp_path, reg, read=unavailable,
        events=lambda: Answer.complete_read([event], how="fixture"),
        deliver=lambda *args: sent.append(args) or "receipt-1",
        receipt=lambda *args: pytest.fail("unrelated packet reconciled"),
    )
    old = json.dumps(["overdue", "lab-2", "2026-01-01", "admin"])
    pending = {"admin": {"keys": [old, json.dumps(["unlock", "lab-3", "episode", None])],
                         "attempted": True, "marker": "existing", "receipt_id": "prior"}}
    alerter.path.parent.mkdir()
    alerter.path.write_text(json.dumps({"entries": {old: 123}, "pending": pending}))
    assert alerter.sweep() == ["bob"]
    assert alerter.sweep() == []
    assert len(sent) == 1
    retained = json.loads(alerter.path.read_text())
    assert retained["entries"][old] == 123
    assert retained["pending"] == pending


class StaleBoard:
    """Pending unlocks whose items are closed with every gate lapsed."""

    def __init__(self, tmp_path, monkeypatch, count=37):
        self.root, self.exact, self.batches, self.logs = tmp_path, [], [], []
        (tmp_path / "notify").mkdir()
        self.broken = False
        self.tracker = SdTracker(store=str(tmp_path / "fixture"))
        at = "2026-01-01T12:00:00Z"
        self.events = {f"lab-{n}": dict(
            kind="unlock", id=f"lab-{n}", episode=f"seeds:unlock:lab-{n}:1",
            recipient="bob", observed_at=at) for n in range(count)}
        self.rows = {key: dict(
            id=key, assignee="bob", status="closed", priority=1, revision=4,
            gates=dict(status="exact", gates=[dict(state="lapsed", recheck_at=at)]))
            for key in self.events}
        self.tracker._bd = self.show
        self.tracker._use_remote_projection = lambda: True
        self.tracker.prove_store = lambda: None
        monkeypatch.setattr("shantytown.seeds_plate.item_revisions", self.revisions)
        monkeypatch.delenv("ST_UNLOCK_READ_HOLD", raising=False)

    def show(self, verb, key, *_):
        self.exact.append(key)
        return subprocess.CompletedProcess((), 0, json.dumps([self.rows[key]]))

    def revisions(self, _proof, keys, *, timeout):
        self.batches.append(list(keys))
        if self.broken:
            raise TimeoutError
        return {key: self.rows[key]["revision"] for key in keys}

    def sweep(self):
        self.exact.clear(), self.batches.clear(), self.logs.clear()
        return [row["id"] for row in lapse.project(
            self.root, self.tracker, list(self.events.values()), *crew(True), self.logs.append)]


def test_unchanged_stale_unlocks_do_not_repeat_every_exact_read(tmp_path, monkeypatch):
    board = StaleBoard(tmp_path, monkeypatch)
    assert board.sweep() == [] and len(board.exact) == 37 and not board.batches
    assert "closed item with lapsed gates" in board.logs[0]
    path = tmp_path / "notify" / "unlock-held.json"
    held = json.loads(path.read_text())
    path.write_text(json.dumps({k: dict(r, read_at=r["read_at"] - 86400)
                                for k, r in held.items()}))
    for _ in range(5):
        assert board.sweep() == []
        assert not board.exact and len(board.batches) == 1
        assert "unlock UNKNOWN for 37 unchanged items" in board.logs[0]


@pytest.mark.parametrize("up", [True, False])
def test_legacy_open_hold_delivers_and_acks_once(tmp_path, monkeypatch, up):
    board = StaleBoard(tmp_path, monkeypatch, count=36)
    board.sweep()
    path = tmp_path / "notify" / "unlock-held.json"
    held = json.loads(path.read_text())
    for key, row in board.rows.items():
        row["status"] = "open"
        held[key]["reason"] = "open item with lapsed gates"
    path.write_text(json.dumps(held))
    tracker = board.tracker
    tracker.reconcile_blockers = lambda: None
    tracker.unlock_events = lambda *a, **kw: Answer.complete_read(
        list(board.events.values()), how="pending")
    receipts = {}
    tracker.unlock_receipt = lambda key, episode: receipts.get(episode)

    def ack(key, episode, receipt):
        assert episode == board.events[key]["episode"] and episode not in receipts
        receipts[episode] = receipt
        del board.events[key]

    tracker.ack_unlock = ack
    sent = []
    assert sweep(tmp_path, tracker, up, sent) == ["bob" if up else "admin"]
    assert "36 unlocked" in sent[0][2]
    assert list(receipts.values()) == ["receipt-1"] * 36
    assert not json.loads(path.read_text()) and not lapse.digest(tmp_path)[0]
    board.exact.clear()
    for _ in range(5):
        assert sweep(tmp_path, tracker, up, sent) == []
    assert not board.exact and len(sent) == 1


def test_changed_revision_or_generation_is_read_in_the_same_sweep(tmp_path, monkeypatch):
    board = StaleBoard(tmp_path, monkeypatch)
    board.sweep(), board.sweep()
    ready, replayed = list(board.events)[:2]
    board.rows[ready].update(status="open", revision=5, gates=dict(status="exact", gates=[]))
    board.events[replayed]["episode"] = f"seeds:unlock:{replayed}:2"
    assert board.sweep() == [ready]
    assert {ready, replayed} <= set(board.exact)
    assert len(board.exact) == 2
    assert ready not in json.loads((tmp_path / "notify" / "unlock-held.json").read_text())


def test_unreadable_revisions_keep_unknown_and_the_rotation(tmp_path, monkeypatch):
    board = StaleBoard(tmp_path, monkeypatch)
    board.sweep()
    board.broken = True
    assert board.sweep() == [] and len(board.exact) == lapse.HELD_REREADS
    assert "unlock revisions UNKNOWN (TimeoutError)" in board.logs[0]


def test_an_item_missing_from_the_revision_read_is_read_exactly(tmp_path, monkeypatch):
    board = StaleBoard(tmp_path, monkeypatch, count=8)
    board.sweep()
    monkeypatch.setattr("shantytown.seeds_plate.item_revisions", lambda *a, **k: {})
    board.sweep()
    assert len(board.exact) == 8


@pytest.mark.parametrize("change", ["rollback", "corrupt", "local"])
def test_exact_reads_resume_without_a_usable_hold(tmp_path, monkeypatch, change):
    board = StaleBoard(tmp_path, monkeypatch)
    board.sweep()
    path = tmp_path / "notify" / "unlock-held.json"
    if change == "rollback":
        monkeypatch.setenv("ST_UNLOCK_READ_HOLD", "0")
    elif change == "corrupt":
        path.write_text("[")
    else:
        board.tracker._use_remote_projection = lambda: False
    assert board.sweep() == [] and len(board.exact) == 37


def test_failed_reads_and_active_gates_are_never_held(tmp_path, monkeypatch):
    board = StaleBoard(tmp_path, monkeypatch, count=8)
    for key, row in board.rows.items():
        if key == "lab-0":
            row["gates"]["status"] = "unknown"
        else:
            row["gates"]["gates"].append(dict(state="active", recheck_at="2099-01-01T00:00:00Z"))
    for _ in range(2):
        assert board.sweep() == [] and len(board.exact) == 8


def test_item_revisions_reads_all_items_in_one_bound_query(monkeypatch):
    from shantytown import seeds_plate
    queries = []
    rows = [dict(requested="lab-1", revision=4), dict(requested="lab-2", revision=1),
            dict(requested="lab-2", revision=2), dict(requested="lab-3", revision="7")]

    def query(_proof, text, _timeout):
        queries.append(text)
        return dict(rows=rows)
    monkeypatch.setattr(seeds_plate, "_query", query)
    proof = SimpleNamespace(graph="https://seeds.local/project/lab")
    assert seeds_plate.item_revisions(proof, ["lab-1", "lab-2", "lab-3", "lab-4"]) == {"lab-1": 4}
    assert len(queries) == 1 and "VALUES" not in queries[0]
    rows.append(dict(requested="foreign", revision=4))
    with pytest.raises(ValueError, match="identity"):
        seeds_plate.item_revisions(proof, ["lab-1"])


@pytest.mark.parametrize("fenced", [True, False])
def test_schema_timeout_delivers_pending_unlock_under_existing_fence(
        tmp_path, monkeypatch, capsys, fenced):
    board = StaleBoard(tmp_path, monkeypatch, count=1)
    board.rows["lab-0"]["status"] = "blocked"
    tracker = SdTracker(quipu="http://fixture.invalid", prefix="lab")
    tracker.prove_store = lambda: SimpleNamespace(graph="https://seeds.local/project/lab")
    tracker._bd = board.show
    writes, sent, receipts = [], [], []

    def timeout_ask(proof, statement, timeout):
        assert statement.startswith("ASK")
        raise TimeoutError()

    monkeypatch.setattr("shantytown.seeds_plate._query", timeout_ask)
    tracker.reconcile_blockers = lambda: writes.append("reconcile")
    tracker.unlock_events = lambda *a, **kw: Answer.complete_read(
        list(board.events.values()), how="pending")
    tracker.unlock_receipt = lambda *args: receipts[0] if receipts else None
    tracker.ack_unlock = lambda key, episode, receipt: receipts.append(receipt)
    fence = tmp_path / "notify" / "unlock-reconcile.json"
    fence.write_text(json.dumps({"unknown": fenced}))

    assert sweep(tmp_path, tracker, True, sent) == ["bob"]
    assert len(sent) == 1 and receipts == ["receipt-1"]
    assert writes == ([] if fenced else ["reconcile"])
    assert json.loads(fence.read_text()) == {"unknown": fenced}
    assert capsys.readouterr().out.count("unlock ledger check UNKNOWN (StoreUnproven)") == 1
