"""An idle worker is left to its own lead only while that lead is PROVEN alive.

Every check drives the real drain entrypoint with the screens a pane really shows.
An earlier attempt passed on stubbed verdicts the real reader never returns, and
hid a worker whose lead was logged out, out of budget or a bare shell. So each
case first shows the worker left to a live lead and then, with one thing changed,
back on the administrator's list: it fails without the routing and without the proof.
"""
from __future__ import annotations

import json

import pytest

from shantytown import stop_event, stop_failure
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

    drain.root, drain.panes = tmp_path, panes
    return drain


def fail_stop(root, agent, **payload):
    """A failed stop, recorded by the code that records them."""
    stop_failure.capture(root, agent, payload, to="chief", events=FilesEvents(root / "other"),
                         plate=lambda _who: (None, None), deliver=lambda *a, **k: True)


@pytest.mark.parametrize("screen", [IDLE_PANE, BUSY_PANE], ids=["idle", "busy"])
def test_a_live_lead_gets_its_idle_worker_and_the_administrator_does_not(fleet, screen):
    fleet.panes.screens["p-lead"] = screen
    assert ASSIGN not in fleet("chief")
    assert "left to their own lead: kelly (lead)" in fleet.err     # said, not silent
    fleet("lead", frm="kelly")                     # its stop still arrives there
    (fleet.root / "crew" / "pat.json").write_text(json.dumps(
        dict(role="worker", reports_to="lead", pane="p-pat")))
    fleet.panes.screens["p-pat"] = IDLE_PANE
    fleet.panes.foregrounds["p-pat"] = "claude"
    told = fleet("lead", frm="pat")
    assert ASSIGN in told
    assert "other —" not in told and "chief —" not in told         # its own reports only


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
])
def test_a_lead_not_proven_alive_leaves_the_worker_with_the_administrator(fleet, change):
    assert ASSIGN not in fleet("chief")
    change(fleet.panes)
    assert ASSIGN in fleet("chief")


@pytest.mark.parametrize("payload", [
    dict(error="authentication_failed"), dict(error="rate_limit"), dict(error="server_error"),
], ids=lambda p: p["error"])
def test_a_lead_whose_stop_failed_is_not_proven_by_its_idle_screen(fleet, payload):
    assert ASSIGN not in fleet("chief")
    fail_stop(fleet.root, "lead", **payload)
    assert ASSIGN in fleet("chief")


def test_a_held_or_retired_lead_leaves_the_worker_with_the_administrator(fleet):
    from shantytown import agent_hold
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
    assert ASSIGN not in fleet("chief")
    fleet.panes.screens["p-kelly"] = screen
    assert ASSIGN in fleet("chief")


@pytest.mark.parametrize("event", [
    dict(reason="lead-unreachable", rose=True), dict(reason="stop-failure"), dict(reason=None),
], ids=["risen", "failed-stop", "plain"])
def test_a_workers_stop_that_reached_the_administrator_stays_on_the_list(fleet, event):
    assert " kelly —" not in fleet("chief")
    told = fleet("chief", frm="kelly", **event)
    assert " kelly —" in told.split("PRIORITIZE")[1]


def test_a_sender_unread_at_first_and_idle_a_moment_later_stays_on_the_list(fleet, monkeypatch):
    """The drain reads the sender's pane, then the list reads it again. A first
    read that failed leaves the sender looking like any idle worker."""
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


def test_an_unread_roster_costs_a_lead_nothing_but_the_list(fleet, monkeypatch):
    def unread(self):
        raise OSError("roster")
    fleet.panes.screens["p-other"] = IDLE_PANE
    fleet.panes.foregrounds["p-other"] = "claude"
    assert ASSIGN in fleet("lead")
    monkeypatch.setattr(stop_event.FilesRegistry, "all", unread)
    told = fleet("lead")
    assert ASSIGN not in told
    assert "PLATE UNKNOWN" not in told and "now ?" not in told
