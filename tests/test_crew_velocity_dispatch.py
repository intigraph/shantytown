"""Crew dispatches in the lead idle clock, through the real `st go` ledger.

A lead who hands ready work to crew was reported idle because the clock only
saw ephemeral spawns. These tests send with the real dispatcher and read the
result through the census that fleet tend publishes. Only the terminal, the
board snapshot and the forge are substituted.
"""
from __future__ import annotations

from contextlib import nullcontext
import hashlib
import json
from types import SimpleNamespace

import pytest

from shantytown import cli, config
from shantytown import crew_velocity as cv
from shantytown import ephemeral as eph
from shantytown import velocity_forge as vf
from shantytown.dispatch import AlreadyHeld, Dispatcher, SendUnverified
from shantytown.dispatch_binding import binding_for
from shantytown.files import FilesRegistry, FilesTracker
from shantytown.protocols import SubmissionObserved
from shantytown.tmux import NullPanes

NOW = 1_800_000_000
PAGE_AFTER = 1200  # the consumer pages above twenty minutes


class Panes(NullPanes):
    def runtime_identity(self, pane):
        return "process-1"

    def send(self, pane, text, **kw):
        super().send(pane, text, **kw)
        if not self._drops:
            return SubmissionObserved(pane, hashlib.sha256(text.encode()).hexdigest())


class World:
    def __init__(self, root, monkeypatch):
        self.root, self.now = root, NOW
        monkeypatch.setattr(cv.time, "time", lambda: float(self.now))
        (root / "crew").mkdir()
        for name, pane in (("worker", "%5"), ("other", "%6"), ("lead-a", "%7")):
            (root / "crew" / f"{name}.json").write_text(json.dumps(dict(pane=pane, harness="codex")))
        self.registry = FilesRegistry(root / "crew")
        self.tracker = FilesTracker(root / "items")
        for item in ("work-1", "work-2"):
            self.tracker.update(item, title="bounded work", status="open", priority=2)
        self.panes = Panes(screen="", created={"%5": 123, "%6": 124, "%7": 125})
        self.binding = binding_for(root, self.tracker, self.registry, self.panes)
        self.ledger = root / "dispatch-receipts"
        self.ledger.mkdir()  # healthy and empty; its absence is a separate case
        self.ready = [{"id": "queued-1", "priority": 1, "assignee": "lead-a"}]
        self.jobs, self.live = [], []
        (root / "shantytown.toml").write_text(
            '[velocity]\ncensus = "%s"\nrepos = ["github.com/o/r"]\n' % (root / "v.json"))
        self.cfg = config.load(root)
        monkeypatch.setattr(eph, "records", lambda root, include_archive=False, where=None:
                            [r for r in self.jobs if where is None or where(r)])
        monkeypatch.setattr(eph, "live", lambda root: list(self.live))
        monkeypatch.setattr(cli, "_tracker", lambda a, **k: self.tracker)
        monkeypatch.setattr(cli, "_priority_snapshot", lambda a, **kw: (list(self.ready), []))
        monkeypatch.setattr(cli, "_live_by_governor", lambda *a: {})
        monkeypatch.setattr(vf.Forges, "repo_work", lambda *args: None)
        monkeypatch.setattr(vf.Forges, "repo_events", lambda self, source, cutoff: cv.repo_row(
            cutoff - cv.MERGE_COVERAGE_S - 1, [], [], cutoff))

    def at(self, minute):
        self.now = NOW + minute * 60
        return self

    def go(self, item="work-1", worker="worker", sender="lead-a", **kw):
        return Dispatcher(self.registry, self.tracker, self.panes, sender=sender,
                          binding=self.binding).go(item, worker, **kw)

    def release(self, item="work-1"):
        self.tracker.update(item, status="open", assignee="")

    def tend(self):
        lead = SimpleNamespace(name="lead-a", role="lead", retired=False,
                               pane="%7", harness="codex",
                               effective_roles=lambda: ("lead",))
        cli._crew_velocity(SimpleNamespace(root=str(self.root)), self.cfg, [lead], self.panes,
                           {"base": object()},
                           {"base": SimpleNamespace(max_agents=7, signal_lost=False)})
        return json.loads((self.root / "v.json").read_text())

    def idle(self):
        census = self.tend()
        assert census["complete"] is True, census
        return census["idle_with_ready_seconds"]["lead-a"]

    def receipt(self):
        path, = self.ledger.glob("*.json")
        return path, json.loads(path.read_text())


@pytest.fixture
def world(tmp_path, monkeypatch):
    return World(tmp_path, monkeypatch)


# ---------------------------------------------------------------- acceptance timeline

def test_crew_dispatch_at_15_holds_the_page_until_after_35(world):
    assert world.at(0).idle() == 0
    world.at(15).go()
    assert world.at(21).idle() == 360
    assert world.at(35).idle() == 1200 <= PAGE_AFTER
    assert world.at(36).idle() == 1260 > PAGE_AFTER


CODEX_IDLE = "\u203a Ask Codex to do anything\n  model default \u00b7 ~/work\n  ? for shortcuts"
CODEX_WAIT = ("\u2022 Waiting for background terminal (19m 52s \u2022 esc to interrupt) \u00b7 1 background t\u2026\n"
              "  \u2514 deploy --watch\n\n") + CODEX_IDLE
CLAUDE_TURN = "\u273b Working\u2026 (4m 2s \u00b7 esc to interrupt)\n\u276f\u00a0\n"
SHELL_LEFT = "\u273b Crunched for 7m 56s \u00b7 1 shell still running\n\u276f\u00a0\n"


@pytest.mark.parametrize("screen", [CODEX_WAIT, CLAUDE_TURN])
def test_a_running_turn_is_not_idle_and_the_clock_starts_when_it_ends(world, screen):
    assert world.at(0).idle() == 0
    world.panes.screen = screen
    for minute in (5, 21, 90):
        assert world.at(minute).idle() == 0
    world.panes.screen = CODEX_IDLE
    assert world.at(95).idle() == 0
    assert world.at(115).idle() == 1200 <= PAGE_AFTER
    assert world.at(116).idle() == 1260 > PAGE_AFTER


@pytest.mark.parametrize("screen", [
    CODEX_IDLE, "", "$ ",
    # An agent talking about a turn, far above its composer, is not in one.
    "the pane said esc to interrupt\n" + "prose\n" * 40 + CODEX_IDLE])
def test_an_idle_lead_still_pages(world, screen):
    world.panes.screen = screen
    assert world.at(0).idle() == 0
    assert world.at(21).idle() == 1260 > PAGE_AFTER


@pytest.mark.parametrize("source", ["screen", "codex daemon"])
def test_a_command_left_running_holds_the_page_for_one_hour_only(world, monkeypatch, source):
    from shantytown import codex_shells
    monkeypatch.setattr(codex_shells, "count", lambda *a, **k: 1 if source != "screen" else 0)
    world.panes.screen = SHELL_LEFT if source == "screen" else CODEX_IDLE
    assert world.at(0).idle() == 0
    assert world.at(21).idle() == 0
    assert world.at(59).idle() == 0
    assert world.at(60).idle() == 3600 > PAGE_AFTER


@pytest.mark.parametrize("damage", ["down", "unreadable"])
def test_an_unread_pane_is_not_proof_of_work(world, monkeypatch, damage):
    def failed(*a, **k):
        raise OSError("no terminal")
    world.panes.screen = CODEX_WAIT
    monkeypatch.setattr(world.panes, *(("exists", lambda pane: False) if damage == "down"
                                       else ("capture", failed)))
    assert world.at(0).idle() == 0
    assert world.at(21).idle() == 1260 > PAGE_AFTER


def test_no_dispatch_pages_after_20(world):
    assert world.at(0).idle() == 0
    assert world.at(20).idle() == 1200 <= PAGE_AFTER
    assert world.at(21).idle() == 1260 > PAGE_AFTER


def test_dispatch_carries_lead_recipient_item_identity_and_original_time(world):
    plan = world.at(15).go()
    assert cv.crew_dispatches(world.root) == [cv.Dispatch(
        id=plan.receipt_id, lead="lead-a", recipient="worker", item="work-1", at=NOW + 900)]


# ---------------------------------------------------------------- what must not reset

def _dropped(w):
    w.panes._drops = True
    with pytest.raises(SendUnverified):
        w.go()
    assert w.receipt()[1]["state"] == "prepared"


def _claim_uncertain(w):
    w.go()
    path, row = w.receipt()
    path.write_text(json.dumps(dict(row, state="assigning", assignment=None)))


def _retired(w):
    _dropped(w)
    w.binding.supersede(w.receipt()[1]["id"])
    assert w.receipt()[1]["state"] == "superseded"


@pytest.mark.parametrize("act", [
    _dropped, _claim_uncertain, _retired,
    lambda w: w.panes.send("%5", "how is it going?"),   # chat
    lambda w: w.go(dry_run=True),
    lambda w: w.go(sender="lead-b"),                     # somebody else's dispatch
    lambda w: w.go(sender=None),                         # nobody to attribute it to
    lambda w: w.go(worker="lead-a"),                     # a lead picking up its own work
], ids=["unverified", "uncertain-claim", "retired", "chat", "dry-run", "other-lead",
        "unattributed", "self"])
def test_only_an_attributable_successful_dispatch_resets(world, act):
    world.at(0).idle()
    act(world.at(15))
    assert world.at(21).idle() == 1260


def test_replay_and_repeat_to_the_same_holder_keep_the_original_time(world):
    world.at(0).idle()
    first = world.at(5).go()
    # Same scope again: the receipt is replayed, not minted.
    replay = world.at(15).go()
    assert replay.replayed and replay.receipt_id == first.receipt_id
    assert world.at(16).idle() == 660
    # The scope moved but the worker still holds it: refused, nothing minted.
    world.tracker.update("work-1", notes="edited")
    with pytest.raises(AlreadyHeld):
        world.at(17).go()
    # Released and sent back to the same worker: a new receipt, same recipient.
    world.release()
    again = world.at(18).go()
    assert again.receipt_id != first.receipt_id
    assert world.at(19).idle() == 840
    # Handed to somebody else: a changed holder does count.
    world.release()
    world.at(20).go(worker="other")
    assert world.at(21).idle() == 60


def test_late_completion_counts_from_the_original_send(world):
    """`st go --complete` stamps its own submission time; the dispatch is older."""
    world.at(0).idle()
    _dropped(world.at(5))
    ident = world.receipt()[1]["id"]
    assert world.at(14).idle() == 840
    world.panes.observed_submission = lambda pane, text, *a: SubmissionObserved(
        pane, hashlib.sha256(text.encode()).hexdigest())
    Dispatcher(world.registry, world.tracker, world.panes, sender="lead-a",
               binding=world.at(15).binding).complete("work-1", "worker", receipt=ident)
    row = world.receipt()[1]
    assert row["state"] == "assigned" and row["submission"]["at"] == NOW + 900
    assert world.at(16).idle() == 660


# ---------------------------------------------------------------- coverage

def test_empty_ledger_is_healthy_and_a_missing_one_is_unknown(world):
    assert world.at(0).idle() == 0
    assert world.at(10).idle() == 600
    world.ledger.rmdir()
    census = world.at(11).tend()
    assert census["complete"] is False and "dispatch receipt" in census["why"]
    # The unread pass neither reset nor extended the clock.
    world.ledger.mkdir()
    assert world.at(21).idle() == 1260


def _rewrite(**change):
    def act(path, row):
        path.write_text(json.dumps(dict(row, **change)))
    return act


@pytest.mark.parametrize("damage", [
    lambda path, row: path.write_text("{"),
    lambda path, row: path.write_text("[]"),
    lambda path, row: path.write_text(json.dumps({k: v for k, v in row.items() if k != "request"})),
    _rewrite(request={"sender": "lead-b"}),     # attribution no longer matches its digest
    _rewrite(assignment=None),
    _rewrite(submission=None),
    _rewrite(created="yesterday"),
    _rewrite(created=True),
    _rewrite(created=float("nan")),
    _rewrite(created=NOW + 86400),              # would hold the clock at zero for a day
], ids=["truncated", "not-an-object", "no-request", "sender-changed", "no-assignment",
        "no-submission", "text-time", "bool-time", "nan-time", "future-time"])
def test_unreadable_dispatch_evidence_is_unknown_not_idle(world, damage):
    world.at(0).idle()
    world.at(15).go()
    damage(*world.receipt())
    census = world.at(21).tend()
    assert census["complete"] is False and "dispatch receipt" in census["why"]


@pytest.mark.parametrize("proof", [
    {"assignment": "assigned"},
    {"submission": True},
    {"submission": {"kind": "other", "at": NOW + 900}},
    {"submission": {"kind": "adapter-exact-body"}},
    {"submission": {"kind": "adapter-exact-body", "at": True}},
    {"submission": {"kind": "adapter-exact-body", "at": float("nan")}},
])
def test_assigned_state_requires_both_proofs(world, proof):
    world.at(0).idle()
    world.at(15).go()
    _rewrite(**proof)(*world.receipt())
    assert world.at(21).tend()["complete"] is False


@pytest.mark.parametrize("partial", [False, True])
def test_failed_scan_invalidates_census(world, monkeypatch, partial):
    world.at(0).idle()
    world.at(15).go()
    scan = cv.os.scandir
    receipt, _ = world.receipt()

    def interrupted():
        yield receipt
        raise OSError("scan interrupted")

    def denied(path):
        if path == world.ledger:
            if partial:
                return nullcontext(interrupted())
            raise PermissionError("cannot list receipts")
        return scan(path)

    with monkeypatch.context() as patch:
        patch.setattr(cv.os, "scandir", denied)
        census = world.at(21).tend()
    assert census["complete"] is False and "dispatch receipt" in census["why"]
    assert world.at(22).idle() == 420


@pytest.mark.parametrize("field, value", [
    ("receipt", "0" * 32),
    ("revision", None),
    ("revision", True),
    ("revision", "3"),
    ("revision", 3.0),
    ("revision", 0),
])
def test_invalid_assignment_proof_is_unknown(world, field, value):
    world.at(0).idle()
    world.at(15).go()
    path, row = world.receipt()
    row["assignment"][field] = value
    path.write_text(json.dumps(row))
    assert world.at(21).tend()["complete"] is False


def test_assignment_must_advance_the_receipt_revision(world):
    world.at(0).idle()
    world.at(15).go()
    path, row = world.receipt()
    row["assignment"]["revision"] = row["revision"]
    path.write_text(json.dumps(row))
    assert world.at(21).tend()["complete"] is False


def test_ledger_past_its_bound_is_unknown(world, monkeypatch):
    world.at(15).go()
    monkeypatch.setattr(cv, "RECEIPT_LIMIT", 0)
    assert world.at(21).tend()["complete"] is False


def test_ledger_scan_stops_at_first_excess_receipt(world, monkeypatch):
    world.at(15).go()
    path, _ = world.receipt()

    def entries():
        yield path
        pytest.fail("read past the first excess receipt")

    monkeypatch.setattr(cv, "RECEIPT_LIMIT", 0)
    monkeypatch.setattr(cv.os, "scandir", lambda path: nullcontext(entries()))
    with pytest.raises(cv.Unknown, match="dispatch receipt"):
        cv.crew_dispatches(world.root)


# ---------------------------------------------------------------- preserved behaviour

def test_empty_ready_live_job_and_spawn_still_reset(world):
    world.at(0).idle()
    ready, world.ready = world.ready, []
    assert world.at(15).idle() == 0
    world.ready = ready
    assert world.at(16).idle() == 0 and world.at(20).idle() == 240

    job = {"name": "eph-1", "harness": "claude", "spawned_by": "lead-a", "spawned_at": NOW + 1260}
    world.jobs, world.live = [job], [job]
    census = world.at(22).tend()
    assert census["idle_with_ready_seconds"]["lead-a"] == 0
    # Two host slots bind before either harness does, so they are one budget.
    assert census["lanes"] == {"shared": {"live_eph": 1, "allowed": 2}}
    world.live = []
    after = world.at(23).tend()
    assert after["complete"] is True and after["idle_with_ready_seconds"]["lead-a"] == 0
    assert after["lanes"] == {"shared": {"live_eph": 0, "allowed": 2}}


def test_the_newest_of_spawn_and_crew_dispatch_wins(world):
    world.at(0).idle()
    world.at(5).go()
    world.jobs = [{"name": "eph-1", "harness": "claude", "spawned_by": "lead-a",
                   "spawned_at": NOW + 600}]
    assert world.at(11).idle() == 60
    world.at(12).go("work-2")
    assert world.at(13).idle() == 60


def test_crew_dispatch_leaves_ephemeral_utilization_alone(world):
    before = world.at(0).tend()
    world.at(15).go()
    after = world.at(16).tend()
    assert after["idle_with_ready_seconds"]["lead-a"] == 60
    assert after["lanes"] == before["lanes"]
    assert set(after) == set(before)
