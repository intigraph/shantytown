"""An idle worker is left to its own lead only when that lead WAS TOLD of it, by a
block that left its stop hook, and only while that lead is PROVEN alive.

Every check drives the real drain entrypoint with the screens a pane really shows.
An earlier attempt passed on stubbed verdicts the real reader never returns, and
hid a worker whose lead was logged out, out of budget or a bare shell. So each
case first shows the worker left to a live, told lead and then, with one thing
changed, back on the administrator's list: it fails without the routing and without
the proof. A second attempt took the worker off the list because the lead WOULD see
it in its next block; a quiet lead has no next block, and nobody was told.
"""
from __future__ import annotations

import json
import os
import time
from pathlib import Path

import pytest

from shantytown import notice_bundle, stop_event, stop_failure, triage
from shantytown.answer import Answer
from shantytown.events import FilesEvents
from shantytown.runtime import settings_for_role
from tests.test_auth_dead import AUTH_DEAD_PANE, BUSY_PANE, IDLE_PANE
from tests.test_stop_event import FOREIGN_CMDLINE, PICKER_SCREEN

LIMIT_PANE = f"● Usage limit reached · resets in 3h\n\n{IDLE_PANE}"
# The sentence codex ends a turn with; the runtime's own banner check misses it.
CODEX_LIMIT_PANE = ("■ You've hit your usage limit. Please try again at "
                    f"2027-01-17T08:00:00Z.\n\n{IDLE_PANE}")
OLD_LOGIN_PANE = AUTH_DEAD_PANE.replace("❯ ", "task\n" * 12 + "❯ ")
ASSIGN = "assign work kelly"
CODEX_PANE = (Path(__file__).parent / "fixtures/codex_input/codex-0177-placeholder-80x24.txt").read_text()
RULE = "─" * 80
# A turn in flight keeps the input box on screen, under the spinner.
WORKING_PANE = f"{BUSY_PANE}\n\n{RULE}\n❯ \n{RULE}\n  ⏵⏵ bypass permissions on (shift+tab to cycle)"
BANNER_PANE = " ▐▛███▜▌   Claude Code v2.1.214\n  ⏸ manual mode on · ? for shortcuts"


class Panes:
    """The tmux adapter's readers over seeded screens; None = the read fails."""

    def __init__(self, drain_cmdline):
        self.screens = {"p-chief": IDLE_PANE, "p-lead": IDLE_PANE, "p-kelly": IDLE_PANE}
        self.foregrounds = dict.fromkeys(self.screens, "claude")
        self.cmdlines = dict.fromkeys(self.screens, drain_cmdline)
        self.delivery_root = None

    def exists(self, pane):
        return pane in self.screens

    def foreground(self, pane):
        return self.foregrounds[pane]

    def cmdline(self, pane):
        if self.cmdlines[pane] is OSError:
            raise OSError("process unreadable")
        return self.cmdlines[pane]

    def capture(self, pane, history=0, attrs=False, **_):
        if self.screens[pane] is None:
            raise OSError("capture failed")
        return self.screens[pane]


@pytest.fixture
def fleet(tmp_path, monkeypatch, capsys):
    crew = tmp_path / "crew"
    crew.mkdir()
    for name, role, to in (("chief", "administrator", None), ("lead", "lead", "chief"),
                           ("kelly", "worker", "lead"), ("other", "worker", "chief")):
        (crew / f"{name}.json").write_text(json.dumps(
            dict(role=role, reports_to=to, pane=f"p-{name}")))
    settings = tmp_path / "lead.settings.json"
    settings.write_text(json.dumps(settings_for_role("lead", root=tmp_path)))
    (tmp_path / "launched").mkdir()
    (tmp_path / "launched" / "lead.json").write_text("{}")
    panes = Panes(f"claude --settings {settings}")
    monkeypatch.setattr(stop_event, "Tmux", lambda **kw: panes)
    monkeypatch.setattr(stop_event, "_stop_identity", lambda reg, panes, me: me)
    monkeypatch.setattr("shantytown.job_launch.local_job", lambda: None)

    def drain(me, *, frm="other", **event):
        """What `me` is told at a stop that `frm`'s event caused."""
        event = {"reason": "turn-ended", "rose": False, **event}
        FilesEvents(tmp_path / "events").persist(to=me, frm=frm, **event)
        monkeypatch.setenv("SHANTY_AGENT", me)
        assert stop_event.main(["drain", "--root", str(tmp_path)]) == 0
        out = capsys.readouterr()
        payload = json.loads(out.out)
        assert payload["decision"] == "block"      # no stop became quieter
        assert f"{frm} stopped" in payload["reason"]
        drain.err = out.err
        return payload["reason"]

    def quiet(me):
        """A stop of `me` with nothing waiting for it: it must stay a plain stop."""
        monkeypatch.setenv("SHANTY_AGENT", me)
        assert stop_event.main(["drain", "--root", str(tmp_path)]) == 0
        assert capsys.readouterr().out == ""

    def tell():
        """kelly stops and its lead's own stop hook hands that to the lead."""
        told = drain("lead", frm="kelly", reason=None)   # as a plain stop is sent
        assert "kelly stopped 0s ago — now: idle · tracker now: no open item" in told
        return told

    drain.root, drain.panes, drain.quiet, drain.tell = tmp_path, panes, quiet, tell
    return drain


def fail_stop(root, agent, **payload):
    """A failed stop, recorded by the code that records them."""
    stop_failure.capture(root, agent, payload, to="chief", events=FilesEvents(root / "other"),
                         plate=lambda _who: (None, None), deliver=lambda *a, **k: True)


@pytest.mark.parametrize("screen", [IDLE_PANE, WORKING_PANE, CODEX_PANE],
                         ids=["idle", "busy", "codex"])
def test_a_told_live_lead_keeps_its_idle_worker_off_the_administrators_list(fleet, screen):
    assert ASSIGN in fleet("chief")
    fleet.tell()
    fleet.panes.screens["p-lead"] = screen
    for _ in range(3):
        assert ASSIGN not in fleet("chief")
        assert "own lead was told of: kelly (lead)" in fleet.err   # said, not silent
        fleet.quiet("lead")                        # and the lead gets no extra block


def test_a_lead_that_was_not_told_leaves_the_worker_with_the_administrator(fleet):
    """One report, no stop event of its own: over several stops nobody else hears."""
    for _ in range(3):
        fleet.quiet("lead")
        assert ASSIGN in fleet("chief")
    FilesEvents(fleet.root / "events").persist(to="lead", frm="kelly", reason=None, rose=False)
    assert ASSIGN in fleet("chief")                # waiting for the lead is not told


def test_a_block_about_another_report_does_not_count_as_told(fleet):
    told = fleet("lead", frm="other")
    assert "kelly" not in told
    assert ASSIGN in fleet("chief")


@pytest.mark.parametrize("bundle", [False, True], ids=["plain", "notice-bundle"])
def test_a_failed_delivery_to_the_lead_leaves_the_worker_with_the_administrator(
        fleet, monkeypatch, bundle):
    """The event is marked delivered before its text is printed."""
    if bundle:
        notice_bundle.connect(fleet.root).close()

    def broken(*a, **kw):
        if kw.get("file") is None:
            raise BrokenPipeError
    events = FilesEvents(fleet.root / "events")
    events.persist(to="lead", frm="kelly", reason=None, rose=False)
    monkeypatch.setenv("SHANTY_AGENT", "lead")
    with monkeypatch.context() as patch:
        patch.setattr(notice_bundle if bundle else stop_event, "print", broken, raising=False)
        with pytest.raises(BrokenPipeError):
            stop_event.main(["drain", "--root", str(fleet.root)])
    assert not events.pending("lead")              # nobody will deliver it again
    for _ in range(2):
        assert ASSIGN in fleet("chief")


def test_a_told_lead_through_the_notice_bundle_counts(fleet):
    notice_bundle.connect(fleet.root).close()
    fleet.tell()
    assert ASSIGN not in fleet("chief")


def test_a_new_stop_of_the_worker_must_be_told_again(fleet):
    fleet.tell()
    assert ASSIGN not in fleet("chief")
    FilesEvents(fleet.root / "events").persist(to="lead", frm="kelly", reason=None, rose=False)
    assert ASSIGN in fleet("chief")


def test_a_lead_told_of_a_held_item_was_not_told_of_an_idle_worker(fleet, monkeypatch):
    from shantytown.protocols import WorkItem
    plates = {"kelly": WorkItem("it-9", "Fix the gauge", status="in_progress")}
    monkeypatch.setattr(stop_event, "_plate_reader", lambda *a, **kw: plates.get)
    assert "held it-9" in fleet("lead", frm="kelly", reason=None)
    plates.clear()
    assert ASSIGN in fleet("chief")


@pytest.mark.parametrize("event", [dict(reason="stop-failure"), dict(reason=None, rose=True)],
                         ids=["failed-stop", "risen"])
def test_only_a_plain_stop_tells_a_lead_that_its_worker_is_idle(fleet, event):
    fleet("lead", frm="kelly", **event)
    assert ASSIGN in fleet("chief")


def _relaunch(root):
    os.utime(root / "launched" / "lead.json", (1, 1))


@pytest.mark.parametrize("change", [
    pytest.param(_relaunch, id="lead-relaunched"),
    pytest.param(lambda root: (root / "launched" / "lead.json").unlink(), id="launch-unknown"),
    pytest.param(lambda root: [p.write_text("{") for p in (root / "idle-told").iterdir()],
                 id="record-torn"),
    pytest.param(lambda root: [p.write_text("[]") for p in (root / "idle-told").iterdir()],
                 id="record-malformed"),
    pytest.param(lambda root: (root / "crew" / "kelly.json").write_text(json.dumps(
        dict(role="worker", reports_to="second", pane="p-kelly"))), id="other-lead"),
])
def test_a_told_record_that_no_longer_fits_is_no_proof(fleet, change):
    (fleet.root / "crew" / "second.json").write_text(json.dumps(
        dict(role="lead", reports_to="chief", pane="p-lead")))
    launched = fleet.root / "launched"
    (launched / "second.json").write_text("{}")
    os.utime(launched / "second.json", ns=(1, (launched / "lead.json").stat().st_mtime_ns))
    fleet.tell()
    assert ASSIGN not in fleet("chief")
    change(fleet.root)
    assert ASSIGN in fleet("chief")


def test_a_lead_with_no_launch_on_record_is_never_proven_told(fleet):
    (fleet.root / "launched" / "lead.json").unlink()
    fleet.tell()
    assert ASSIGN in fleet("chief")


def test_a_lead_told_of_an_unread_worker_was_not_told_that_it_is_idle(fleet):
    fleet.panes.screens["p-kelly"] = None
    assert "now: ? " in fleet("lead", frm="kelly", reason=None)
    fleet.panes.screens["p-kelly"] = IDLE_PANE
    assert ASSIGN in fleet("chief")


def test_a_bare_receipt_after_a_failed_render_tells_no_lead(fleet, monkeypatch, capsys):
    """Another reader took part of the batch and the rest could not be rendered."""
    events = FilesEvents(fleet.root / "events")
    events.persist(to="lead", frm="other", reason=None, rose=False)
    events.persist(to="lead", frm="kelly", reason=None, rose=False)
    drain, compose, calls = FilesEvents.drain, stop_event._compose_reason, []

    def shared(self, me, accept=None):
        taken = drain(self, me, accept)
        return [e for e in taken if e.frm == "kelly"]

    def once(*a, **kw):
        calls.append(a)
        if len(calls) > 1:
            raise RuntimeError("render")
        return compose(*a, **kw)
    monkeypatch.setenv("SHANTY_AGENT", "lead")
    with monkeypatch.context() as patch:
        patch.setattr(FilesEvents, "drain", shared)
        patch.setattr(stop_event, "_compose_reason", once)
        assert stop_event.main(["drain", "--root", str(fleet.root)]) == 0
    told = json.loads(capsys.readouterr().out)["reason"]
    assert "kelly" in told and "idle" not in told and len(calls) == 2
    assert ASSIGN in fleet("chief")


def test_a_lead_that_did_nothing_does_not_hide_its_worker_for_good(fleet, monkeypatch):
    fleet.tell()
    assert ASSIGN not in fleet("chief")
    now = time.time
    monkeypatch.setattr(stop_event.time, "time", lambda: now() + stop_event.TOLD_FOR)
    assert ASSIGN in fleet("chief")


@pytest.mark.parametrize("change", [
    pytest.param(lambda p: p.screens.update({"p-lead": AUTH_DEAD_PANE}), id="login-expired"),
    pytest.param(lambda p: p.screens.update({"p-lead": OLD_LOGIN_PANE}), id="login-expired-above"),
    pytest.param(lambda p: p.screens.update({"p-lead": LIMIT_PANE}), id="usage-limit"),
    pytest.param(lambda p: p.screens.update({"p-lead": CODEX_LIMIT_PANE}), id="usage-limit-codex"),
    pytest.param(lambda p: p.screens.update({"p-lead": f"{LIMIT_PANE}\n{BUSY_PANE}"}),
                 id="usage-limit-spinner"),
    pytest.param(lambda p: p.screens.update({"p-lead": PICKER_SCREEN}), id="on-a-question"),
    pytest.param(lambda p: p.foregrounds.update({"p-lead": "bash"}), id="bare-shell-old-ui"),
    pytest.param(lambda p: p.screens.update({"p-lead": "user@host:~$ "}), id="shell-prompt"),
    pytest.param(lambda p: p.foregrounds.update({"p-lead": None}), id="program-unread"),
    pytest.param(lambda p: p.screens.update({"p-lead": ""}), id="screen-empty"),
    pytest.param(lambda p: p.screens.update({"p-lead": None}), id="screen-unread"),
    pytest.param(lambda p: p.cmdlines.update({"p-lead": None}), id="wiring-unread"),
    pytest.param(lambda p: p.cmdlines.update({"p-lead": OSError}), id="wiring-read-raises"),
    pytest.param(lambda p: p.cmdlines.update({"p-lead": FOREIGN_CMDLINE}), id="cannot-drain"),
    pytest.param(lambda p: p.screens.pop("p-lead"), id="no-pane"),
    # No input box on screen: the drain's own verdict for each of these is not "?".
    pytest.param(lambda p: p.screens.update({"p-lead": BANNER_PANE}), id="starting-banner"),
    pytest.param(lambda p: p.screens.update({"p-lead": IDLE_PANE.splitlines()[-1]}),
                 id="last-row-only"),
    pytest.param(lambda p: p.screens.update({"p-lead": BUSY_PANE}), id="busy-cut-off"),
    pytest.param(lambda p: p.screens.update({"p-lead": "\n".join(CODEX_PANE.splitlines()[:8])}),
                 id="codex-starting"),
    pytest.param(lambda p: p.screens.update({"p-lead": "\n".join(CODEX_PANE.splitlines()[-2:])}),
                 id="codex-footer-only"),
    pytest.param(lambda p: p.screens.update({"p-lead": "• Working (42s • esc to interrupt)"}),
                 id="codex-busy-cut-off"),
])
def test_a_lead_not_proven_alive_leaves_the_worker_with_the_administrator(fleet, change):
    fleet.tell()
    assert ASSIGN not in fleet("chief")
    change(fleet.panes)
    assert ASSIGN in fleet("chief")


@pytest.mark.parametrize("payload", [
    dict(error="authentication_failed"), dict(error="rate_limit"), dict(error="server_error"),
], ids=lambda p: p["error"])
def test_a_lead_whose_stop_failed_is_not_proven_by_its_idle_screen(fleet, payload):
    fleet.tell()
    assert ASSIGN not in fleet("chief")
    fail_stop(fleet.root, "lead", **payload)
    assert ASSIGN in fleet("chief")


def test_a_held_or_retired_lead_leaves_the_worker_with_the_administrator(fleet):
    from shantytown import agent_hold
    fleet.tell()
    assert ASSIGN not in fleet("chief")
    agent_hold.hold(fleet.root, "lead", "chief")
    assert ASSIGN in fleet("chief")
    agent_hold.clear(fleet.root, "lead")
    assert ASSIGN not in fleet("chief")
    card = fleet.root / "crew" / "lead.json"
    card.write_text(json.dumps({**json.loads(card.read_text()), "retired": True}))
    assert ASSIGN in fleet("chief")


@pytest.mark.parametrize("screen", [AUTH_DEAD_PANE, LIMIT_PANE], ids=["login", "limit"])
def test_a_worker_that_cannot_work_is_not_left_to_its_lead(fleet, screen):
    fleet.tell()
    assert ASSIGN not in fleet("chief")
    fleet.panes.screens["p-kelly"] = screen
    assert ASSIGN in fleet("chief")


@pytest.mark.parametrize("event", [
    dict(reason="lead-unreachable", rose=True), dict(reason="stop-failure"), dict(reason=None),
], ids=["risen", "failed-stop", "plain"])
def test_a_workers_stop_that_reached_the_administrator_stays_on_the_list(fleet, event):
    fleet.tell()
    assert " kelly —" not in fleet("chief")
    told = fleet("chief", frm="kelly", **event)
    assert " kelly —" in told.split("PRIORITIZE")[1]


def test_a_sender_unread_at_first_and_idle_a_moment_later_stays_on_the_list(fleet, monkeypatch):
    """The drain reads the sender's pane, then the list reads it again. A first
    read that failed leaves the sender looking like any idle worker."""
    fleet.tell()
    assert ASSIGN not in fleet("chief")
    read, failed = fleet.panes.capture, []

    def flaky(pane, *a, **kw):
        if pane == "p-kelly" and not failed:
            failed.append(pane)
            raise OSError("capture failed")
        return read(pane, *a, **kw)
    monkeypatch.setattr(fleet.panes, "capture", flaky)
    assert ASSIGN in fleet("chief", frm="kelly")
    assert failed


def test_a_lead_sees_every_fact_of_its_block_when_another_report_is_unreadable(
        fleet, monkeypatch, capsys):
    """One plate read covers all owners it is asked for, and fails as a whole."""
    class Board:
        def prepare_roster(self, owners):
            self.broken = "pat" in owners

        def plate_rows(self, owner):
            if self.broken:
                return Answer.capped([], how="roster", caveat="HTTP 408")
            return Answer.complete_read([dict(
                id="it-9", title="Fix the gauge", status="in_progress", priority=1,
                assignee=owner)] if owner == "kelly" else [], how="roster")
    monkeypatch.setattr("shantytown.sd.br_like_tracker", lambda *a, **kw: Board())
    (fleet.root / "shantytown.toml").write_text('[env]\nSHANTY_BACKEND="seeds"\n')
    (fleet.root / "crew" / "pat.json").write_text(json.dumps(
        dict(role="worker", reports_to="lead", pane="p-pat")))
    told = fleet("lead", frm="kelly")
    assert "tracker now: held it-9 (in_progress)" in told
    assert "unreadable" not in told


def test_the_screens_above_are_what_they_claim():
    """The drain's own verdict calls the boxless screens idle or busy, so only the
    input box tells them from a lead that can work."""
    runtime = stop_event.ClaudeRuntime(None, lambda _card: None)
    for screen in (BANNER_PANE, IDLE_PANE.splitlines()[-1], BUSY_PANE):
        assert triage.input_state(screen) == triage.INPUT_ABSENT
        assert triage.work_state(screen, runtime.shows_ready_ui(screen)) in (
            triage.IDLE, triage.BUSY)
