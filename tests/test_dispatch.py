"""The tests ARE the design. Two of them are the reason this repo exists.

- test_dry_run_writes_nothing:  --dry-run from commit one. A real sling was
  fired as a diagnostic during design and hooked an agent with work nobody
  meant to assign.
- test_budget_*:  count the calls, don't hold a stopwatch. gt sling would have
  passed a "feels fine" check on a quiet night.
"""
from __future__ import annotations
import json
from dataclasses import replace
from pathlib import Path

import pytest

from shantytown.dispatch import Dispatcher
from shantytown.feed_audit import FeedAudit
from shantytown.files import FilesRegistry, FilesTracker
from shantytown.tmux import NullPanes


class CountingTracker(FilesTracker):
    """Wraps the real tracker and counts. The budget is a test, not a vibe."""

    def __init__(self, root):
        super().__init__(root)
        self.gets = 0
        self.updates = 0

    def get(self, item_id):
        self.gets += 1
        return super().get(item_id)

    def update(self, item_id, **fields):
        self.updates += 1
        return super().update(item_id, **fields)


@pytest.fixture
def world(tmp_path: Path):
    reg_dir = tmp_path / "crew"; reg_dir.mkdir()
    (reg_dir / "ellie.json").write_text(json.dumps(
        {"role": "worker", "reports_to": "malcolm", "pane": "%5"}))
    (reg_dir / "nopane.json").write_text(json.dumps({"role": "worker"}))
    trk_dir = tmp_path / "items"
    tracker = CountingTracker(trk_dir)
    tracker.update("item-1", title="Restore the den service", status="open")
    tracker.updates = 0  # setup doesn't count against the budget
    panes = NullPanes()
    return Dispatcher(FilesRegistry(reg_dir), tracker, panes), tracker, panes


def test_dry_run_writes_nothing(world):
    """--dry-run is non-negotiable and it is FIRST, not last."""
    d, tracker, panes = world
    before = tracker.get("item-1"); tracker.gets = 0

    plan = d.go("item-1", "ellie", dry_run=True)

    assert tracker.updates == 0, "dry-run wrote to the tracker"
    assert panes.sent == [], "dry-run sent keys"
    assert tracker.get("item-1") == before, "dry-run mutated state"
    assert "would:" in plan.render()


def test_dry_run_is_idempotent(world):
    """Run it twice. Ask the question without the consequence."""
    d, tracker, _ = world
    d.go("item-1", "ellie", dry_run=True)
    d.go("item-1", "ellie", dry_run=True)
    assert tracker.updates == 0


def test_dispatch_actually_dispatches(world):
    """vision.md item 1: dispatch a real item to a real agent, no Gas Town."""
    d, tracker, panes = world
    d.go("item-1", "ellie")
    after = tracker.get("item-1")
    assert after.status == "in_progress"
    assert after.assignee == "ellie"
    assert len(panes.sent) == 1
    pane, text = panes.sent[0]
    assert pane == "%5"
    assert "item-1" in text


def test_production_dispatch_records_claim_send_and_correlation(world, tmp_path):
    _d, tracker, panes = world
    audit = FeedAudit(tmp_path)
    d = Dispatcher(_d.registry, tracker, panes, audit=audit)
    plan = d.go("item-1", "ellie")
    rows = [json.loads(line) for line in audit.path.read_text().splitlines()]
    assert [r["state"] for r in rows] == ["dispatch_pending", "claim_committed", "input_sent"]
    assert all(r["serve_id"] == plan.serve_id for r in rows)
    assert f"[st serve:{plan.serve_id} worker:ellie]" in panes.sent[0][1]


def test_budget_counts_not_stopwatch(world):
    """docs/cli.md: tracker calls <= 3, sends 1, waits for ack 0.

    gt sling --dry-run: 51.54s, 63 Dolt connections, and it writes NOTHING.
    A stopwatch would have passed that on a quiet night. Count the calls.

    THE CEILING MOVED FROM 2 TO 3, ONCE, AND ONLY FOR THE READ-BACK (aegis-8xc5w).
    Recorded here rather than quietly edited, because a budget that rises whenever
    it is inconvenient is not a budget. The third call is `go` re-reading the row
    it just wrote: `st go` printed "-> in progress" while the store still said
    `open`, intermittently, and nothing in the system could tell which dispatches
    had actually taken. A read is what this budget is CHEAP for — the 63
    connections it was written against were resolution churn answering one
    question, not a confirmation that a write landed. The next thing that wants a
    fourth call has to make its own argument here.
    """
    d, tracker, panes = world
    tracker.gets = 0; tracker.updates = 0

    d.go("item-1", "ellie")

    assert tracker.gets + tracker.updates <= 3, (
        f"budget blown: {tracker.gets} gets + {tracker.updates} updates > 3"
    )
    assert len(panes.sent) == 1


def test_budget_dry_run_is_read_only(world):
    d, tracker, panes = world
    tracker.gets = 0; tracker.updates = 0
    d.go("item-1", "ellie", dry_run=True)
    assert tracker.updates == 0
    assert tracker.gets <= 1


def test_refuses_before_writing_when_no_pane(world):
    """Refusal is a precondition failure and it happens BEFORE any write."""
    d, tracker, panes = world
    tracker.updates = 0
    with pytest.raises(LookupError, match="no pane"):
        d.go("item-1", "nopane")
    assert tracker.updates == 0, "refused AND still wrote — half-dispatch"
    assert panes.sent == []


def test_refuses_unknown_agent(world):
    d, tracker, _ = world
    tracker.updates = 0
    with pytest.raises(LookupError, match="no such agent"):
        d.go("item-1", "ghost")
    assert tracker.updates == 0


# --- socket: bare tmux cannot see a named server, and says "down" instead of erroring ---

def test_tmux_socket_is_threaded_into_every_command():
    """Standing shantytown up on its own host printed `down` for all 8 crew while
    every one was live on a named socket. Bare tmux does not error on a socket
    it cannot see — it returns an empty list, exit 0. A false negative about
    liveness is the worst answer this adapter can give."""
    from shantytown.tmux import Tmux
    t = Tmux(socket="my-socket")
    assert t._cmd("list-panes") == ["tmux", "-L", "my-socket", "list-panes"]
    # -L must precede the subcommand or tmux rejects it
    assert t._cmd("send-keys", "-t", "p")[:4] == ["tmux", "-L", "my-socket", "send-keys"]


def test_tmux_socket_defaults_to_bare_tmux():
    from shantytown.tmux import Tmux
    assert Tmux(socket=None)._cmd("list-panes") == ["tmux", "list-panes"]


def test_tmux_socket_reads_env(monkeypatch):
    from shantytown.tmux import Tmux
    monkeypatch.setenv("SHANTY_TMUX_SOCKET", "sock1")
    assert Tmux()._cmd("ls") == ["tmux", "-L", "sock1", "ls"]


def test_exists_matches_session_names_not_only_pane_ids():
    """Our panes are addressed by session name (crew-ian); #{pane_id} only
    ever yields %N, so a pane_id-only check reports down for every agent."""
    from shantytown.tmux import Tmux
    import subprocess
    t = Tmux()
    out = subprocess.CompletedProcess([], 0, stdout="%1 crew-ian\n%2 other\n", stderr="")
    orig = subprocess.run
    try:
        subprocess.run = lambda *a, **k: out
        assert t.exists("crew-ian") is True
        assert t.exists("crew-nobody") is False
    finally:
        subprocess.run = orig


# --- do not STEAL work another agent already holds (aegis-uvw5 / the 7yeb shape) ---

def test_dispatching_an_item_another_agent_HOLDS_is_refused(world):
    """plan() used to read the item and overwrite status/assignee unconditionally,
    so dispatching an item someone else held silently reassigned it and two agents
    worked it in parallel. Measured 2026-07-19: two agents investigated aegis-uvw5
    five minutes apart, ran the same commands, hit the same wall — duplicated
    effort no tool ever flagged. The refusal must write NOTHING and send NOTHING."""
    from shantytown.dispatch import AlreadyAssigned
    d, tracker, panes = world
    tracker.update("item-1", assignee="kelly", status="in_progress")
    tracker.updates = 0

    with pytest.raises(AlreadyAssigned) as ei:
        d.go("item-1", "ellie")

    assert ei.value.holder == "kelly" and ei.value.requested == "ellie"
    assert tracker.updates == 0, "refusal still wrote to the tracker"
    assert panes.sent == [], "refusal still sent keys"
    assert tracker.get("item-1").assignee == "kelly", "the holder was overwritten"


def test_re_dispatching_to_the_SAME_holder_is_allowed(world):
    """A re-nudge is not a steal. This is how you recover a dropped send, so it
    must not be collateral damage of the anti-steal guard (the positive control)."""
    d, tracker, panes = world
    tracker.update("item-1", assignee="ellie", status="in_progress")
    tracker.updates = 0

    d.go("item-1", "ellie")

    assert panes.sent, "re-nudging the current holder was blocked"


def test_reassign_flag_takes_it_deliberately(world):
    """Reassignment is a real operation — it just has to be deliberate rather than
    a silent side effect of dispatching."""
    d, tracker, panes = world
    tracker.update("item-1", assignee="kelly", status="in_progress")
    tracker.updates = 0

    d.go("item-1", "ellie", reassign=True)

    assert panes.sent, "--reassign did not take the item"
    assert tracker.get("item-1").assignee == "ellie"


def test_serving_a_CLOSED_item_is_REFUSED_not_resurrected(world):
    """CLOSED IS TERMINAL for the serve path (aegis-vuh33).

    This test used to assert the OPPOSITE — that a closed bead gets dispatched
    (`panes.sent`), on the theory that its stale assignee "must not become a
    permanent lock". That theory was right about the assignee and wrong about the
    outcome: serving the bead reverted it to in_progress, re-doing finished work
    and forging a phantom "bd close lost my write" bug report (aegis-rqbs / 5vgss
    / i9ish, measured 2026-07-24 — arnold recorded that false data-plane
    conclusion in durable memory before dolt_history disproved it). A closed bead
    is refused for being CLOSED, not passed through to a resurrection.
    """
    d, tracker, panes = world
    tracker.update("item-1", assignee="kelly", status="closed")
    tracker.updates = 0

    from shantytown.dispatch import Closed
    with pytest.raises(Closed):
        d.go("item-1", "ellie")

    assert not panes.sent, "a closed bead was served — finished work re-dispatched"
    assert tracker.updates == 0, "a closed bead's status was written (resurrected)"
    assert tracker.get("item-1").status == "closed", "the bead was reverted from closed"


def test_serving_a_closed_item_to_its_OWN_owner_is_still_refused(world):
    """The specimens reverted their OWN beads (assignee == server), so the fix
    must not have a same-owner hole — the AlreadyAssigned guard never fired for
    those, which is exactly how they slipped through before."""
    d, tracker, panes = world
    tracker.update("item-1", assignee="ellie", status="closed")
    tracker.updates = 0

    from shantytown.dispatch import Closed
    with pytest.raises(Closed):
        d.go("item-1", "ellie")
    assert tracker.get("item-1").status == "closed"


def test_reassign_does_not_resurrect_a_closed_item(world):
    """--reassign takes work from a live holder; it does not raise the dead.
    Closed is refused even with the deliberate-takeover flag — reopening is a
    separate act."""
    d, tracker, panes = world
    tracker.update("item-1", assignee="kelly", status="closed")
    tracker.updates = 0

    from shantytown.dispatch import Closed
    with pytest.raises(Closed):
        d.go("item-1", "ellie", reassign=True)
    assert tracker.get("item-1").status == "closed"


# --- BLOCKED is a decision, and serving it overwrites the decision (internal-ref) ---
#
# Exactly the CLOSED shape one status over, and unguarded for the same reason:
# plan() writes status=in_progress on serve, so a dispatch silently converts
# "nobody should work this yet" into "somebody is working this now".
#
# MEASURED on the author of the fix. A P1 was set to blocked with its gate written
# on the bead, `bd show` confirmed BLOCKED, and a dispatch served it back as
# in_progress. The status was gone and the bead was on a plate. Critically this
# DEFEATED the plate-reader exclusion shipped hours earlier: excluding blocked
# from plates is worthless if the dispatch path launders the status on the way in.

def test_serving_a_BLOCKED_item_is_refused(world):
    d, tracker, panes = world
    tracker.update("item-1", assignee="kelly", status="blocked")
    tracker.updates = 0

    from shantytown.dispatch import Blocked
    with pytest.raises(Blocked):
        d.go("item-1", "ellie")

    assert not panes.sent, "a blocked bead was served — an unadvanceable item on a plate"
    assert tracker.updates == 0, "a blocked bead's status was written"
    assert tracker.get("item-1").status == "blocked", "the block was overwritten by a dispatch"


def test_serving_a_BLOCKED_item_to_its_OWN_holder_is_still_refused(world):
    """The measured specimen was served back to the agent who had just blocked it,
    so assignee == server. The AlreadyAssigned guard never fires for that, which
    is exactly how it slipped through."""
    d, tracker, panes = world
    tracker.update("item-1", assignee="ellie", status="blocked")
    tracker.updates = 0

    from shantytown.dispatch import Blocked
    with pytest.raises(Blocked):
        d.go("item-1", "ellie")
    assert tracker.get("item-1").status == "blocked"


def test_reassign_does_not_UNBLOCK_an_item(world):
    """--reassign takes work from a live holder; it does not overrule a block.
    Unblocking is a separate deliberate act, same as reopening."""
    d, tracker, panes = world
    tracker.update("item-1", assignee="kelly", status="blocked")
    tracker.updates = 0

    from shantytown.dispatch import Blocked
    with pytest.raises(Blocked):
        d.go("item-1", "ellie", reassign=True)
    assert tracker.get("item-1").status == "blocked"


def test_an_OPEN_item_is_still_served(world):
    """The discrimination control. Without it the guard could refuse everything
    and all three assertions above would still pass."""
    d, tracker, panes = world
    tracker.update("item-1", assignee="", status="open")
    p = d.go("item-1", "ellie")
    assert p is not None and panes.sent, "the guard refused a workable item"
    assert tracker.get("item-1").status == "in_progress"


# --- an UNMET BLOCKER is the third variant of the same hole (internal-ref) ----
#
# plan() refused CLOSED, then BLOCKED, on one sentence: serving writes
# status=in_progress, so a dispatch must not put work on a plate nobody can
# advance. An item whose `blocks` dependency is still open is exactly that.
#
# MEASURED: a P1 was dispatched to an agent while `bd ready` correctly EXCLUDED
# it, because its blocker — a filed, open telemetry gap — was unmet. The tracker
# had the right answer and the dispatch path never asked.
#
# These use a tracker that CAN express blockers. The files backend has no
# dependency model at all, which is exactly why `open_blockers` empty must mean
# "none known" and never "ready" — see the control at the end.

class _BlockedTracker(CountingTracker):
    """A tracker that reports open blockers, the way the beads backend does."""

    def __init__(self, root, blockers=()):
        super().__init__(root)
        self._blockers = tuple(blockers)

    def get(self, item_id):
        item = super().get(item_id)
        return replace(item, open_blockers=self._blockers)


class _PartlyReadableTracker(FilesTracker):
    """A tracker that COUNTED more dependency rows than it could hand back — the
    aegis-kt7jr shape, where a `blocks` edge points at an id that resolves in no
    reachable store and bd drops the row from `dependencies` while still counting
    it in `dependency_count`."""

    def __init__(self, root, unreadable):
        super().__init__(root)
        self._unreadable = unreadable
        self.updates = 0

    def update(self, item_id, **fields):
        self.updates += 1
        return super().update(item_id, **fields)

    def get(self, item_id):
        return replace(super().get(item_id), unreadable_deps=self._unreadable)


def _blocked_world(tmp_path, blockers, *, assignee="", status="open"):
    reg_dir = tmp_path / "crew2"; reg_dir.mkdir()
    (reg_dir / "ellie.json").write_text(json.dumps(
        {"role": "worker", "reports_to": "malcolm", "pane": "%5"}))
    trk = _BlockedTracker(tmp_path / "items2", blockers)
    trk.update("item-1", title="t", status=status, assignee=assignee)
    trk.updates = 0
    panes = NullPanes()
    d = Dispatcher(FilesRegistry(reg_dir), trk, panes)
    return d, trk, panes


def test_an_item_with_an_UNMET_blocker_is_refused(tmp_path):
    d, trk, panes = _blocked_world(tmp_path, ("item-blocker",))

    from shantytown.dispatch import HasOpenBlocker
    with pytest.raises(HasOpenBlocker) as ei:
        d.go("item-1", "ellie")

    assert "item-blocker" in str(ei.value), "the refusal must NAME what is blocking"
    assert not panes.sent, "served work that cannot be advanced"
    assert trk.updates == 0, "wrote status on an unservable item"


def test_the_refusal_states_ITS_OWN_reading_and_asserts_NOTHING_about_bd(tmp_path):
    """aegis-eqhf6. The message used to end "`bd ready` already excludes it for
    this reason" — an assertion about another tool's behaviour, made by code that
    never asked it.

    On 2026-08-04 sattler hit a case where `bd ready` DID offer a bead this
    refused, and that sentence aimed the diagnosis away from the disagreement:
    it reads as "the two agree, so your ready list must be stale". st cannot
    tell whether bd excluded anything, so it must not say — and this test is on
    the ABSENCE of the claim, because the wording that replaced it will drift and
    the prohibition should survive that.
    """
    d, trk, panes = _blocked_world(tmp_path, ("item-blocker",))
    from shantytown.dispatch import HasOpenBlocker
    with pytest.raises(HasOpenBlocker) as ei:
        d.go("item-1", "ellie")
    msg = str(ei.value)
    assert "already excludes" not in msg, msg
    assert "bd ready" not in msg or "disagree" in msg, (
        "the refusal may only mention `bd ready` to name the DISAGREEMENT as a "
        f"finding — never to vouch for what bd did: {msg}")


# --- dependencies the tracker COUNTED but could not hand us (aegis-kt7jr) ----
# Measured 2026-08-04: aegis-8y80 sat in `bd ready` blocked by gt-9h8wbq8, an id
# that resolves in NO store on this host. `bd show --json` said dependency_count
# 3 and returned 1; `bd dep list` omitted the row; `bd dep tree` printed [READY]
# over it. st built open_blockers from that same array, so BOTH tools agreed the
# item was clear — which is why nothing caught it. The count mismatch is the only
# signal that exists anywhere, and it is in the call st already makes.

def _unreadable_world(tmp_path, n):
    reg = tmp_path / "crew3"; reg.mkdir()
    (reg / "ellie.json").write_text(json.dumps({"role": "worker", "pane": "%5"}))
    trk = _PartlyReadableTracker(tmp_path / "items3", n)
    trk.update("item-1", title="t", status="open")
    trk.updates = 0
    panes = NullPanes()
    return Dispatcher(FilesRegistry(reg), trk, panes), trk, panes


def test_an_item_with_UNREADABLE_dependencies_is_dispatched_but_SAYS_SO(tmp_path):
    """It DISPATCHES — we cannot know the dropped rows' type, so refusing would
    refuse work over what might be a `relates-to` link, which is the
    cannot-tell-manufacturing-a-refusal this module commits against. What it must
    not do is stay SILENT, because silence here is indistinguishable from a clean
    item and that is the whole defect."""
    d, trk, panes = _unreadable_world(tmp_path, 2)
    p = d.go("item-1", "ellie")
    assert panes.sent, "refused on a cannot-tell — see the docstring"
    assert trk.get("item-1").status == "in_progress"
    assert p.unreadable_deps == 2
    assert "UNREADABLE" in p.render()


def test_an_item_whose_dependencies_ALL_RESOLVED_says_nothing(tmp_path):
    """THE CONTROL, and the one that makes the test above worth having. A warning
    that fires on every dispatch is a warning nobody reads by the second day —
    the same vigilance-fatigue argument notify.py makes for its dedup."""
    d, trk, panes = _unreadable_world(tmp_path, 0)
    p = d.go("item-1", "ellie")
    assert p.unreadable_deps == 0
    assert "UNREADABLE" not in p.render()


def _canned_bd(row):
    """The REAL BeadsTracker.get parsing a canned `bd show --json` payload.

    Deliberately not a local re-implementation of the arithmetic: a test that
    recomputes what the code computes passes forever while the code drifts under
    it, which is the same class of non-evidence as a verifier never seen failing.
    The suite forbids a real `bd` subprocess (conftest), so the subprocess is
    what gets faked — not the logic under test.
    """
    from shantytown.beads import BeadsTracker
    from types import SimpleNamespace

    class _Fake(BeadsTracker):
        def _bd(self, *args):
            return SimpleNamespace(returncode=0, stdout=json.dumps(row), stderr="")

    return _Fake().get(row.get("id", "x"))


def test_a_PLACEHOLDER_dependency_is_counted_UNREADABLE_under_br():
    """Pinned to the MEASURED br shape, not a guess (aegis-kt7jr).

    br 0.5.8-aegis.2, on a store seeded with one resolvable, one external and one
    missing target, returned ALL THREE rows — an unresolvable target comes back
    as a stand-in carrying its own marker:

        id=external:hq-v88  status=blocked     title='⏳ external:hq-v88'
        id=gt-9h8wbq8       status=tombstone   title='[missing issue: gt-9h8wbq8]'

    So the signal is the placeholder, not a count mismatch. This replaces a test
    that asserted `dependency_count(3) - len(1) == 2`, which was bd's behaviour:
    bd counted rows it did not list. br lists them, that subtraction is 0 by
    construction, and NO upstream change can revive it.
    """
    item = _canned_bd({
        "id": "aegis-8y80", "title": "t", "status": "open",
        "dependencies": [
            {"id": "aegis-0v2v", "dependency_type": "discovered-from",
             "status": "closed", "title": "a real bead"},
            {"id": "external:hq-v88", "dependency_type": "related",
             "status": "blocked", "title": "\u23f3 external:hq-v88"},
            {"id": "gt-9h8wbq8", "dependency_type": "blocks",
             "status": "tombstone", "title": "[missing issue: gt-9h8wbq8]"},
        ],
    })
    assert item.unreadable_deps == 2


def test_a_placeholder_BLOCKS_edge_does_not_become_an_OPEN_BLOCKER():
    """sattler's 2026-08-05 ruling, kept true under br.

    br renders an unresolvable `blocks` target as `tombstone`, which is not
    "closed", so without the guard it lands in open_blockers and `st go` REFUSES
    the bead. That is the blocking that was explicitly ruled against: a
    cross-store reference is not an unfinished one, and refusing on it strands
    real work permanently and silently. Warn, never gate.
    """
    item = _canned_bd({
        "id": "aegis-8y80", "title": "t", "status": "open",
        "dependencies": [
            {"id": "gt-9h8wbq8", "dependency_type": "blocks",
             "status": "tombstone", "title": "[missing issue: gt-9h8wbq8]"},
        ],
    })
    assert item.open_blockers == (), "a placeholder must WARN, not block"
    assert item.unreadable_deps == 1, "...and it must still be reported"


def test_a_GENUINELY_TOMBSTONED_bead_is_not_mistaken_for_a_placeholder():
    """THE DISCRIMINATING CONTROL for keying on the title marker.

    `tombstone` is a legitimate status for a real bead, so status alone would
    over-count and fire the warning on ordinary work — the vigilance-fatigue
    failure the render control below guards against. A real tombstone carries its
    own title; only a stand-in carries br's `[missing issue: ...]`.
    """
    item = _canned_bd({
        "id": "z", "title": "t", "status": "open",
        "dependencies": [
            {"id": "aegis-real", "dependency_type": "blocks",
             "status": "tombstone", "title": "a real bead that was tombstoned"},
        ],
    })
    assert item.unreadable_deps == 0
    assert item.open_blockers == (), "a deleted blocker holds nothing"


def test_a_fully_readable_item_reports_ZERO_unreadable(tmp_path):
    """The control on the PARSER, distinct from the control on the render above.
    Everything resolved must produce 0, or the warning fires on every dispatch
    and stops being read."""
    item = _canned_bd({
        "id": "y", "title": "t", "status": "open", "dependency_count": 2,
        "dependencies": [
            {"id": "a", "dependency_type": "blocks", "status": "closed"},
            {"id": "b", "dependency_type": "relates-to", "status": "open"},
        ],
    })
    assert item.unreadable_deps == 0
    assert item.open_blockers == ()


def test_reassign_does_not_bypass_an_unmet_blocker(tmp_path):
    """reassign takes work from a live holder; it does not make blocked work
    workable."""
    d, trk, panes = _blocked_world(tmp_path, ("item-blocker",), assignee="kelly")

    from shantytown.dispatch import HasOpenBlocker
    with pytest.raises(HasOpenBlocker):
        d.go("item-1", "ellie", reassign=True)


def test_NO_blockers_is_served_normally(tmp_path):
    """The discrimination control. An empty list means "none known" — for the
    files backend it is the ONLY possible value — so it must never refuse.
    Without this the guard could refuse everything and both tests above pass."""
    d, trk, panes = _blocked_world(tmp_path, ())
    p = d.go("item-1", "ellie")
    assert p is not None and panes.sent, "an item with no blockers was refused"
    assert trk.get("item-1").status == "in_progress"


def test_handoff_notice_and_record_preserve_dispatch_budget(world,tmp_path):
    from shantytown import cycle_advice as ca
    d,tracker,panes=world
    class Advisor:
        def preview(self,item,card):
            return ca.handoff_preview(tmp_path,item,ca.Situation(card.name,80,400,next_task=item.id),ca.Policy())
        def record(self,agent,preview):
            assert len(panes.sent)==1 and tracker.updates==1 and tracker.gets==2
            ca.record_handoff(tmp_path,agent,preview)
    d.handoff=Advisor()
    plan=d.go('item-1','ellie')
    assert 'cycle advice default: relatedness=UNKNOWN' in panes.sent[0][1]
    assert ca.latest(tmp_path,'ellie').next_task=='item-1'
    assert tracker.gets+tracker.updates==3
    assert plan.handoff_warning==''


def test_handoff_dry_run_and_refused_delivery_do_not_record(world,tmp_path,monkeypatch):
    from shantytown import cycle_advice as ca
    from shantytown.dispatch import SendUnverified
    d,tracker,panes=world
    class Advisor:
        def preview(self,item,card):return {'notice':'cycle advice keep','signal':None}
        def record(self,*args):pytest.fail('non-verified handoff recorded')
    d.handoff=Advisor()
    d.go('item-1','ellie',dry_run=True)
    monkeypatch.setattr(d,'verify',lambda *a:False)
    with pytest.raises(SendUnverified):d.go('item-1','ellie')
    assert tracker.updates==0 and ca.latest(tmp_path,'ellie') is None


def test_advisory_failure_is_unknown_and_does_not_break_verified_dispatch(world):
    d,tracker,panes=world
    class Advisor:
        def preview(self,*args):raise OSError('sensitive detail')
    d.handoff=Advisor()
    p=d.go('item-1','ellie')
    assert tracker.updates==1 and 'cycle advice UNKNOWN (OSError)' in p.text
    assert 'sensitive detail' not in p.text


@pytest.mark.parametrize('marker', [
    {'labels': ('deploy-operation',)},
    {'agent_context': json.dumps({'deploy_admission': {}})},
])
def test_operation_dispatch_refuses_without_tracker_or_pane_mutation(world, monkeypatch, marker):
    from shantytown.dispatch import DeploymentOperation
    d, tracker, panes = world
    original = tracker.get('item-1')
    monkeypatch.setattr(tracker, 'get', lambda _: replace(original, **marker))
    with pytest.raises(DeploymentOperation):
        d.go('item-1', 'ellie', reassign=True)
    assert tracker.updates == 0
    assert panes.sent == []


def test_old_item_echo_cannot_acknowledge_a_new_dispatch(world, tmp_path, monkeypatch):
    from shantytown.dispatch import SendUnverified
    import shantytown.dispatch as dispatch
    d, tracker, panes = world
    audit = FeedAudit(tmp_path)
    d = Dispatcher(d.registry, tracker, panes, audit=audit)
    panes.screen = 'old item-1 [st serve:previous worker:ellie]'
    panes._drops = True
    # The double's capture remains a stale item echo even after the dropped send.
    monkeypatch.setattr(panes, 'capture',
                        lambda *a, **kw: panes.screen if kw.get('history') else '')
    monkeypatch.setattr(dispatch.time, 'sleep', lambda _: None)
    with pytest.raises(SendUnverified):
        d.go('item-1', 'ellie')
    assert tracker.get('item-1').assignee is None
    assert tracker.updates == 0
    rows = [json.loads(line) for line in audit.path.read_text().splitlines()]
    assert [r['state'] for r in rows] == ['dispatch_pending']
    assert rows[0]['serve_id'] != 'previous'


def test_send_interruption_retains_pending_attempt_before_any_assignment(world, tmp_path, monkeypatch):
    d, tracker, panes = world
    audit = FeedAudit(tmp_path)
    d = Dispatcher(d.registry, tracker, panes, audit=audit)
    def interrupted(*_):
        rows = [json.loads(line) for line in audit.path.read_text().splitlines()]
        assert rows[-1]['state'] == 'dispatch_pending'
        raise KeyboardInterrupt()
    monkeypatch.setattr(panes, 'send', interrupted)
    with pytest.raises(KeyboardInterrupt):
        d.go('item-1', 'ellie')
    assert tracker.updates == 0
    assert tracker.get('item-1').assignee is None


@pytest.mark.parametrize("status", ["in_review", "awaiting_acceptance"])
def test_review_wait_refuses_dispatch_and_repool(world, status):
    from shantytown.dispatch import Blocked, RepoolRefused

    dispatcher, tracker, panes = world
    tracker.update("item-1", assignee="kelly", status=status)
    tracker.updates = 0
    with pytest.raises(Blocked, match=status):
        dispatcher.go("item-1", "ellie", reassign=True)
    with pytest.raises(RepoolRefused, match=status):
        dispatcher.repool("item-1")
    assert not panes.sent and tracker.updates == 0
