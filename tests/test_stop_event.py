"""stop_event — SEND (route+persist) and RECEIVE (drain->block, block-once).
shantytown #6 (arnold's ruling). The two tests arnold insisted on:
survival-vs-delivery are separate, and BLOCK-ONCE (deliver once, then idle).
"""
from __future__ import annotations
import pathlib
import tempfile
import time
import json
from pathlib import Path

import pytest

from shantytown import stop_event
from shantytown.runtime import settings_for_role
from shantytown.events import FilesEvents
from shantytown.files import FilesRegistry


def _reg(tmp_path: Path) -> FilesRegistry:
    crew = tmp_path / "crew"; crew.mkdir()
    (crew / "ellie.json").write_text(json.dumps(
        {"role": "worker", "reports_to": "maldoon", "pane": "p-ellie"}))
    (crew / "maldoon.json").write_text(json.dumps(
        {"role": "lead", "reports_to": "hammond", "pane": "p-maldoon"}))
    (crew / "hammond.json").write_text(json.dumps(
        {"role": "administrator", "pane": "p-hammond"}))
    return FilesRegistry(crew)


# A drain-capable launch line. `up` alone is no longer enough to be routed to:
# _lead_is_up now means "will it DRAIN", not "does a pane answer to that name"
# (aegis-0v97). Panes listed in `up` are modelled as st-launched unless the test
# overrides cmdlines to model a FOREIGN launcher.
# REAL files, not string literals: live_wiring PARSES the settings the launch line
# names, so a fake path reads as "cannot tell" and (correctly) rises. Modelling
# drain-capability therefore needs a settings file that genuinely carries drain.
_FAKE = pathlib.Path(tempfile.mkdtemp(prefix="st-stopev-"))
(_FAKE / "settings").mkdir()
(_FAKE / "settings" / "lead.settings.json").write_text(
    json.dumps(settings_for_role("lead", root=_FAKE)))
# A FOREIGN launcher's settings: real, readable, valid — and carrying no
# stop_event hook. This is the gastown shape that made dearing look available.
_FOREIGN = _FAKE / "foreign.settings.json"
_FOREIGN.write_text(json.dumps({"hooks": {"Stop": [
    {"hooks": [{"command": "/home/user/.local/bin/gt costs record &"}]}]}}))

DRAIN_CMDLINE = f"claude --settings {_FAKE / 'settings' / 'lead.settings.json'}"
FOREIGN_CMDLINE = f"claude --settings {_FOREIGN}"


class _Panes:
    def __init__(self, up, screens=None, cmdlines=None):
        self._up = set(up)
        self._screens = dict(screens or {})
        # Default: every live pane is drain-capable, which preserves the intent
        # of every test written before the rule changed. A test that wants the
        # live-but-deaf lead passes cmdlines explicitly.
        self._cmdlines = dict(cmdlines) if cmdlines is not None else None
    def exists(self, pane): return pane in self._up
    # attrs accepted and ignored: these fixtures ARE attribute-carrying
    # screens, so honouring the flag would mean handing back a stripped one.
    # The signature must match the Panes protocol or the double diverges from
    # the thing it stands in for (aegis-c6hli: _liveness now passes attrs=True).
    def capture(self, pane, history=0, attrs=False, *, timeout=None): return self._screens.get(pane, "")
    def cmdline(self, pane):
        if self._cmdlines is not None:
            return self._cmdlines.get(pane)
        return DRAIN_CMDLINE if pane in self._up else None
    def session_name(self, pane): return None


# The two screens the drain-time verdict has to tell apart. Both are real shapes:
# the busy one is Claude Code's spinner footer (the "Envisioning… (39s)" sattler
# found on tim), the idle one is the mode line every crew pane here carries.
BUSY_SCREEN = "✻ Envisioning… (39s · ↑ 1.2k tokens · esc to interrupt)"
IDLE_SCREEN = "⏵⏵ bypass permissions on (shift+tab to cycle) · ← for agents"


def _ready(screen: str) -> bool:
    """The runtime's marker check, as ClaudeRuntime.shows_ready_ui does it."""
    return "shift+tab to cycle" in screen


# --- SEND: route_stop -> persist. survival, and the rise on a down lead ----------

def test_send_persists_to_the_lead_when_up(tmp_path):
    reg = _reg(tmp_path)
    ev = FilesEvents(tmp_path / "events")
    rc = stop_event._send(reg, ev, _Panes({"p-maldoon"}), "ellie")
    assert rc == 0
    got = ev.drain("maldoon")
    assert [(e.frm, e.rose) for e in got] == [("ellie", False)]


def test_send_RISES_to_admin_when_the_lead_is_down(tmp_path):
    """The survival case that matters: the lead is down, so the event must not sit
    for a reader that will never come — it rises to the admin, carrying the reason."""
    reg = _reg(tmp_path)
    ev = FilesEvents(tmp_path / "events")
    rc = stop_event._send(reg, ev, _Panes(set()), "ellie")     # nothing up
    assert rc == 0
    to_admin = ev.drain("hammond")
    assert len(to_admin) == 1
    assert to_admin[0].rose is True
    assert to_admin[0].reason == "lead-unreachable"
    assert ev.drain("maldoon") == [], "a risen event must NOT also sit on the down lead"


# --- RECEIVE: drain -> decision:block+reason, and BLOCK-ONCE ---------------------

def test_drain_emits_block_with_reason_then_idles(tmp_path, capsys):
    ev = FilesEvents(tmp_path / "events")
    ev.persist(to="maldoon", frm="ellie", reason=None, rose=False)

    rc = stop_event._drain(ev, "maldoon")
    assert rc == 0
    out = capsys.readouterr().out
    payload = json.loads(out)
    assert payload["decision"] == "block"        # reaches the MODEL
    assert "ellie stopped" in payload["reason"]
    assert "systemMessage" not in payload         # rail 2: never terminal-only

    # BLOCK-ONCE: the next stop drains nothing -> NO block -> the lead can idle.
    rc2 = stop_event._drain(ev, "maldoon")
    assert rc2 == 0
    assert capsys.readouterr().out == "", "re-blocked a delivered event -> wedge"


def test_drain_with_nothing_pending_is_silent(tmp_path, capsys):
    ev = FilesEvents(tmp_path / "events")
    rc = stop_event._drain(ev, "maldoon")
    assert rc == 0
    assert capsys.readouterr().out == ""          # no block -> idle


def test_interrupted_enrichment_leaves_event_pending(tmp_path, capsys):
    """A hook timeout must not consume a report before it can render it."""
    events = FilesEvents(tmp_path / "events")
    event = events.persist(to="maldoon", frm="ellie", reason=None, rose=False)

    def interrupted_plate(name):
        raise KeyboardInterrupt("hook deadline during tracker read")

    with pytest.raises(KeyboardInterrupt):
        stop_event._drain(events, "maldoon", plate=interrupted_plate)

    assert capsys.readouterr().out == ""
    assert [e.id for e in events.pending("maldoon")] == [event.id]
    stop_event._drain(events, "maldoon")
    assert "ellie stopped" in json.loads(capsys.readouterr().out)["reason"]
    assert events.pending("maldoon") == []


def test_interrupted_workflow_leaves_event_pending(tmp_path, monkeypatch, capsys):
    events = FilesEvents(tmp_path / "events")
    event = events.persist(to="hammond", frm="ellie", reason=None, rose=False)

    def interrupted_workflow(*args, **kwargs):
        raise KeyboardInterrupt("hook deadline during workflow enrichment")

    monkeypatch.setattr(stop_event, "_compose_workflow", interrupted_workflow)
    with pytest.raises(KeyboardInterrupt):
        stop_event._drain(events, "hammond", _reg(tmp_path), _Panes(set()))
    assert capsys.readouterr().out == ""
    assert [e.id for e in events.pending("hammond")] == [event.id]


def test_event_claimed_during_enrichment_is_not_delivered_twice(tmp_path, capsys):
    events = FilesEvents(tmp_path / "events")
    events.persist(to="maldoon", frm="ellie", reason=None, rose=False)
    events.persist(to="maldoon", frm="other", reason=None, rose=False)

    def competing_reader(name):
        events.drain("maldoon", lambda event: event.frm == "ellie")
        return None

    stop_event._drain(events, "maldoon", plate=competing_reader)
    reason = json.loads(capsys.readouterr().out)["reason"]
    assert "other stopped" in reason
    assert "ellie stopped" not in reason
    assert events.pending("maldoon") == []


def test_drain_reason_flags_a_rise(tmp_path, capsys):
    ev = FilesEvents(tmp_path / "events")
    ev.persist(to="hammond", frm="ellie", reason="lead-unreachable", rose=True)
    stop_event._drain(ev, "hammond")
    payload = json.loads(capsys.readouterr().out)
    assert "ROSE: lead-unreachable" in payload["reason"]


def test_a_risen_event_drains_ONCE_even_when_its_sender_is_busy(tmp_path, capsys):
    """aegis-lfo4l: rank 1 called this batch MUST NOT WAIT, but `_drain`
    applied the ordinary mid-flight deferral and marked nothing delivered. The
    same risen events re-blocked the administrator every turn until the 30m
    ceiling. First drain delivers; the second is empty — BLOCK-ONCE."""
    reg = _reg(tmp_path)
    ev = FilesEvents(tmp_path / "events")
    ev.persist(to="maldoon", frm="ellie", reason="lead-unreachable", rose=True)
    busy = _Panes({"p-ellie"}, {"p-ellie": BUSY_SCREEN})

    assert stop_event._drain(ev, "maldoon", reg, busy, _ready) == 0
    first = capsys.readouterr()
    assert "ROSE: lead-unreachable" in json.loads(first.out)["reason"]
    assert "delivered regardless" not in first.err
    assert _pending(tmp_path, "maldoon") == []

    assert stop_event._drain(ev, "maldoon", reg, busy, _ready) == 0
    second = capsys.readouterr()
    assert second.out == "", "same risen event re-blocked a second stop"
    assert second.err == ""


# --- main(): identity + mode guards ---------------------------------------------

def test_main_refuses_without_identity(tmp_path, monkeypatch):
    monkeypatch.delenv("SHANTY_AGENT", raising=False)
    assert stop_event.main(["send", "--root", str(tmp_path)]) == 1


def test_main_rejects_a_bad_mode(tmp_path, monkeypatch):
    monkeypatch.setenv("SHANTY_AGENT", "ellie")
    assert stop_event.main(["frobnicate", "--root", str(tmp_path)]) == 2


def test_main_refuses_when_env_identity_disagrees_with_pane_owner(
        tmp_path, monkeypatch, capsys):
    """is5rv: disagreement must serve and claim nothing, not pick a rail."""
    _reg(tmp_path)
    monkeypatch.setenv("SHANTY_AGENT", "maldoon")
    monkeypatch.setenv("TMUX_PANE", "%42")
    panes = _Panes(set())
    panes.session_name = lambda _pane: "p-ellie"
    monkeypatch.setattr(stop_event, "Tmux", lambda **_: panes)

    assert stop_event.main(["haul", "--root", str(tmp_path)]) == 1
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "SHANTY_AGENT=maldoon" in captured.err
    assert "pane owner=ellie" in captured.err
    assert "served and claimed nothing" in captured.err


def test_main_accepts_matching_env_and_pane_identity(tmp_path, monkeypatch):
    _reg(tmp_path)
    monkeypatch.setenv("SHANTY_AGENT", "ellie")
    monkeypatch.setenv("TMUX_PANE", "%42")
    panes = _Panes({"p-maldoon"})
    panes.session_name = lambda _pane: "p-ellie"
    monkeypatch.setattr(stop_event, "Tmux", lambda **_: panes)

    assert stop_event.main(["send", "--root", str(tmp_path)]) == 0
    got = FilesEvents(tmp_path / "events").drain("maldoon")
    assert [event.frm for event in got] == ["ellie"]


def test_main_resolves_identity_on_the_fleets_declared_tmux_socket(
        tmp_path, monkeypatch):
    _reg(tmp_path)
    (tmp_path / "shantytown.toml").write_text(
        '[tmux]\nsocket = "fleet-socket"\n')
    monkeypatch.setenv("SHANTY_AGENT", "ellie")
    monkeypatch.setenv("TMUX_PANE", "%42")
    panes = _Panes({"p-maldoon"})
    panes.session_name = lambda _pane: "p-ellie"
    seen = []

    def tmux_factory(**kwargs):
        seen.append(kwargs.get("socket"))
        return panes

    monkeypatch.setattr(stop_event, "Tmux", tmux_factory)

    assert stop_event.main(["send", "--root", str(tmp_path)]) == 0
    assert seen == ["fleet-socket"]


def test_main_refuses_a_present_but_stale_remote_control_pane(
        tmp_path, monkeypatch, capsys):
    _reg(tmp_path)
    monkeypatch.setenv("SHANTY_AGENT", "maldoon")
    monkeypatch.setenv("TMUX_PANE", "%stale")
    panes = _Panes(set())
    panes.session_name = lambda _pane: None
    monkeypatch.setattr(stop_event, "Tmux", lambda **_: panes)

    assert stop_event.main(["haul", "--root", str(tmp_path)]) == 1
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "REFUSED" in captured.err
    assert "served and claimed nothing" in captured.err


# --- aegis-w9z1: a stop is a TURN boundary, so the drain checks the pane -------

def _pending(root: Path, to: str) -> list:
    """Undelivered events for `to`, read WITHOUT draining (so a test can assert a
    deferral left the event on the store rather than dropping it)."""
    return [json.loads(p.read_text())
            for p in sorted((root / "events").glob("ev-*.json"))
            if not json.loads(p.read_text())["delivered"]
            and json.loads(p.read_text())["to"] == to]


def test_drain_discards_an_event_whose_sender_is_still_mid_flight(tmp_path, capsys):
    """THE BUG (sattler, 2026-07-19). "tim stopped" arrived while tim was in
    `Envisioning… (39s)`; acting on it would have re-dispatched over live work.

    The obsolete notice must not wake the lead or remain in its pending queue.
    """
    reg = _reg(tmp_path)
    ev = FilesEvents(tmp_path / "events")
    ev.persist(to="maldoon", frm="ellie", reason=None, rose=False)
    panes = _Panes({"p-ellie"}, {"p-ellie": BUSY_SCREEN})

    rc = stop_event._drain(ev, "maldoon", reg, panes, _ready)
    assert rc == 0
    assert capsys.readouterr().out == "", \
        "blocked the lead on a turn boundary — the whole aegis-w9z1 bug"
    assert _pending(tmp_path, "maldoon") == [], "obsolete stop stayed pending"


def test_only_a_NEW_event_delivers_once_the_sender_really_stops(tmp_path, capsys):
    """A new real stop delivers; the obsolete turn boundary never reappears."""
    reg = _reg(tmp_path)
    ev = FilesEvents(tmp_path / "events")
    ev.persist(to="maldoon", frm="ellie", reason=None, rose=False)

    stop_event._drain(ev, "maldoon", reg,
                      _Panes({"p-ellie"}, {"p-ellie": BUSY_SCREEN}), _ready)
    capsys.readouterr()
    assert ev.pending("maldoon") == []
    ev.persist(to="maldoon", frm="ellie", reason=None, rose=False)
    stop_event._drain(ev, "maldoon", reg,
                      _Panes({"p-ellie"}, {"p-ellie": IDLE_SCREEN}), _ready)
    payload = json.loads(capsys.readouterr().out)
    assert "ellie stopped" in payload["reason"]
    assert "now: idle" in payload["reason"]


def test_a_DOWN_sender_is_delivered_not_deferred(tmp_path, capsys):
    """Not-busy is the delivery condition, not is-idle. An agent whose pane is
    gone is exactly who a coordinator must be woken for; deferring it would make
    a dead agent indistinguishable from a working one — silence either way."""
    reg = _reg(tmp_path)
    ev = FilesEvents(tmp_path / "events")
    ev.persist(to="maldoon", frm="ellie", reason=None, rose=False)
    stop_event._drain(ev, "maldoon", reg, _Panes(set()), _ready)
    payload = json.loads(capsys.readouterr().out)
    assert "now: down" in payload["reason"]


def test_the_delivered_line_carries_when_and_what(tmp_path, capsys):
    """The three facts the old payload lacked. `reason` was the ROUTING reason and
    null in every real event, so a coordinator had to go re-read the tracker per
    agent to learn what the agent had even been holding."""
    reg = _reg(tmp_path)
    ev = FilesEvents(tmp_path / "events")
    ev.persist(to="maldoon", frm="ellie", reason=None, rose=False,
               item="it-7", item_status="in_progress")
    stop_event._drain(ev, "maldoon", reg,
                      _Panes({"p-ellie"}, {"p-ellie": IDLE_SCREEN}), _ready)
    reason = json.loads(capsys.readouterr().out)["reason"]
    assert "held it-7 (in_progress)" in reason
    assert "s ago" in reason, "no age — events cannot be ordered or aged"
    assert "now: idle" in reason


def test_stop_snapshot_open_but_tracker_now_empty_names_both_moments(
        tmp_path, capsys):
    """A bead closed after stop must not keep rendering as current open work."""
    reg = _reg(tmp_path)
    ev = FilesEvents(tmp_path / "events")
    ev.persist(to="maldoon", frm="ellie", reason=None, rose=False,
               item="it-7", item_status="open")
    stop_event._drain(ev, "maldoon", reg,
                      _Panes({"p-ellie"}, {"p-ellie": IDLE_SCREEN}), _ready,
                      plate=lambda _name: None)
    reason = json.loads(capsys.readouterr().out)["reason"]
    assert "tracker now: no open item" in reason
    assert "at stop: held it-7 (open) (as of stop" in reason
    assert "tracker now: held it-7" not in reason


def test_stop_snapshot_empty_but_tracker_now_in_progress_names_both_moments(
        tmp_path, capsys):
    """Work started after stop must not remain understated as an empty plate."""
    reg = _reg(tmp_path)
    ev = FilesEvents(tmp_path / "events")
    ev.persist(to="maldoon", frm="ellie", reason=None, rose=False,
               item=None, item_status=None)
    current = type("Item", (), {"id": "it-9", "status": "in_progress"})()
    stop_event._drain(ev, "maldoon", reg,
                      _Panes({"p-ellie"}, {"p-ellie": IDLE_SCREEN}), _ready,
                      plate=lambda _name: current)
    reason = json.loads(capsys.readouterr().out)["reason"]
    assert "tracker now: held it-9 (in_progress)" in reason
    assert "at stop: no open item (as of stop" in reason


def test_an_unstamped_event_says_age_unknown_never_just_now(tmp_path, capsys):
    """Events written before this change have no ts. The reader must say so — a
    stale event rendered as fresh is worse than one that admits it cannot tell."""
    (tmp_path / "events").mkdir()
    (tmp_path / "events" / "ev-1.json").write_text(json.dumps(
        {"to": "maldoon", "frm": "ellie", "reason": None,
         "rose": False, "delivered": False}))          # the OLD schema, verbatim
    reg = _reg(tmp_path)
    stop_event._drain(FilesEvents(tmp_path / "events"), "maldoon", reg,
                      _Panes({"p-ellie"}, {"p-ellie": IDLE_SCREEN}), _ready)
    assert "age unknown" in json.loads(capsys.readouterr().out)["reason"]


def test_a_failed_item_lookup_never_renders_as_no_work(tmp_path, capsys):
    reg = _reg(tmp_path)
    ev = FilesEvents(tmp_path / "events")
    ev.persist(to="maldoon", frm="ellie", reason=None, rose=False,
               item=None, item_status="?")
    stop_event._drain(ev, "maldoon", reg,
                      _Panes({"p-ellie"}, {"p-ellie": IDLE_SCREEN}), _ready)
    reason = json.loads(capsys.readouterr().out)["reason"]
    assert "could not read the tracker" in reason
    assert "no open item" not in reason, \
        "a lookup that failed rendered as a finished plate"


def test_the_double_fire_collapses_to_ONE_line_for_the_agent(tmp_path, capsys):
    """kelly emitted TWO events for one continuous stretch of work. Two lines
    saying "kelly stopped" invite two decisions about one agent."""
    reg = _reg(tmp_path)
    ev = FilesEvents(tmp_path / "events")
    ev.persist(to="maldoon", frm="ellie", reason=None, rose=False, item="it-1")
    ev.persist(to="maldoon", frm="ellie", reason=None, rose=False, item="it-1")
    stop_event._drain(ev, "maldoon", reg,
                      _Panes({"p-ellie"}, {"p-ellie": IDLE_SCREEN}), _ready)
    reason = json.loads(capsys.readouterr().out)["reason"]
    assert reason.count("ellie stopped") == 1
    assert "(2 events)" in reason, "collapsing must not hide the turnover count"


def test_drain_without_a_pane_backend_still_delivers(tmp_path, capsys):
    """No verdict available -> deliver anyway. Refusing to deliver on the strength
    of a check we never ran would be worse than the bug being fixed."""
    ev = FilesEvents(tmp_path / "events")
    ev.persist(to="maldoon", frm="ellie", reason=None, rose=False)
    assert stop_event._drain(ev, "maldoon") == 0
    assert "now: ?" in json.loads(capsys.readouterr().out)["reason"]


def test_send_records_what_the_agent_held(tmp_path):
    reg = _reg(tmp_path)
    items = tmp_path / "items"; items.mkdir()
    (items / "it-7.json").write_text(json.dumps(
        {"title": "the epic", "status": "in_progress", "assignee": "ellie"}))
    ev = FilesEvents(tmp_path / "events")
    assert stop_event._send(reg, ev, _Panes({"p-maldoon"}), "ellie", tmp_path) == 0
    got = ev.drain("maldoon")
    assert (got[0].item, got[0].item_status) == ("it-7", "in_progress")


def test_send_distinguishes_an_empty_plate_from_an_unread_one(tmp_path):
    """No items dir at all is still a READ that succeeded (nothing assigned), so
    it is an empty plate — not the '?' that means the tracker never answered."""
    reg = _reg(tmp_path)
    ev = FilesEvents(tmp_path / "events")
    stop_event._send(reg, ev, _Panes({"p-maldoon"}), "ellie", tmp_path)
    got = ev.drain("maldoon")
    assert (got[0].item, got[0].item_status) == (None, None)


def test_main_send_end_to_end(tmp_path, monkeypatch):
    """main() wires the real registry+events from --root and $SHANTY_AGENT; only
    the pane-liveness backend is faked."""
    _reg(tmp_path)
    monkeypatch.setenv("SHANTY_AGENT", "ellie")
    monkeypatch.delenv("TMUX_PANE", raising=False)
    monkeypatch.setattr(stop_event, "Tmux", lambda **_: _Panes({"p-maldoon"}))
    rc = stop_event.main(["send", "--root", str(tmp_path)])
    assert rc == 0
    got = FilesEvents(tmp_path / "events").drain("maldoon")
    assert [e.frm for e in got] == ["ellie"]


def test_send_RISES_when_the_lead_is_UP_but_CANNOT_DRAIN(tmp_path):
    """THE aegis-0v97 CASE, and the reason `up` stopped meaning "pane exists".

    dearing's pane was resurrected by a FOREIGN launcher (gt-crew-up) carrying
    gastown's settings — real hooks, but no `stop_event` direction. Under the old
    predicate lead_is_up(dearing) was True, so seven workers routed TO it with
    rose=False and nothing rose to the administrator. The lead could not drain,
    so every one of those events was write-only.

    Being restarted made routing WORSE than being down: a down lead at least
    rises. This asserts the live-but-deaf lead now rises too.
    """
    reg = _reg(tmp_path)
    ev = FilesEvents(tmp_path / "events")
    panes = _Panes({"p-maldoon"}, cmdlines={"p-maldoon": FOREIGN_CMDLINE})
    rc = stop_event._send(reg, ev, panes, "ellie")
    assert rc == 0
    assert ev.drain("maldoon") == []              # NOT delivered to the deaf lead
    risen = ev.drain("hammond")                  # rose to the administrator
    assert len(risen) == 1
    assert risen[0].rose is True
    assert risen[0].reason == "lead-unreachable"


def test_positive_control_a_drain_capable_lead_still_receives(tmp_path):
    """The other outcome, on the SAME machinery. Without this, the test above
    would also pass if `up` had simply been hardwired to False — which would
    rise everything to the admin forever and look like a fix."""
    reg = _reg(tmp_path)
    ev = FilesEvents(tmp_path / "events")
    panes = _Panes({"p-maldoon"}, cmdlines={"p-maldoon": DRAIN_CMDLINE})
    stop_event._send(reg, ev, panes, "ellie")
    got = ev.drain("maldoon")
    assert [(e.frm, e.rose) for e in got] == [("ellie", False)]
    assert ev.drain("hammond") == []


def test_unreadable_process_fails_toward_RISING(tmp_path):
    """Cannot-tell must not be read as drain-capable. "Assume it drains" is the
    assumption that lost the events in the first place."""
    reg = _reg(tmp_path)
    ev = FilesEvents(tmp_path / "events")
    panes = _Panes({"p-maldoon"}, cmdlines={})     # pane up, cmdline unreadable
    stop_event._send(reg, ev, panes, "ellie")
    assert ev.drain("maldoon") == []
    assert len(ev.drain("hammond")) == 1


# --- BLOCKED ON A QUESTION reaches the coordinator (aegis-qxc2) -----------------

# A real picker footer, as captured off lowery's pane 2026-07-20. Colour-split per
# word on the live pane; the plain form is what the runtime hands the predicate.
PICKER_SCREEN = "  Chat about this\n\nEnter to select · ↑/↓ to navigate · Esc to cancel"


def _asks(screen: str) -> bool:
    """The runtime's picker check, as ClaudeRuntime.awaiting_answer does it."""
    return "Enter to select" in screen or "Ready to submit your answers?" in screen


def test_a_stop_from_an_agent_ON_A_PICKER_says_so(tmp_path, capsys):
    """The coordinator must learn it WITHOUT scraping a pane — that scrape is the
    whole investigation the stop event exists to save. Before this the verdict
    read `?`, which is honest and gives the reader nothing to do."""
    reg = _reg(tmp_path)
    ev = FilesEvents(tmp_path / "events")
    ev.persist(to="maldoon", frm="ellie", reason=None, rose=False,
               item="it-9", item_status="in_progress")
    stop_event._drain(ev, "maldoon", reg,
                      _Panes({"p-ellie"}, {"p-ellie": PICKER_SCREEN}), _ready,
                      _asks)
    reason = json.loads(capsys.readouterr().out)["reason"]
    assert "now: waiting" in reason
    assert "BLOCKED ON A QUESTION" in reason
    assert "held it-9 (in_progress)" in reason, "the other facts must survive"


def test_without_the_picker_check_the_same_pane_is_only_unsure(tmp_path, capsys):
    """The control. Same screen, no runtime answer — the line degrades to `?`,
    never to a confident verdict, and never crashes the drain."""
    reg = _reg(tmp_path)
    ev = FilesEvents(tmp_path / "events")
    ev.persist(to="maldoon", frm="ellie", reason=None, rose=False,
               item="it-9", item_status="in_progress")
    stop_event._drain(ev, "maldoon", reg,
                      _Panes({"p-ellie"}, {"p-ellie": PICKER_SCREEN}), _ready)
    reason = json.loads(capsys.readouterr().out)["reason"]
    assert "now: ?" in reason
    assert "BLOCKED ON A QUESTION" not in reason


def test_a_waiting_sender_is_DELIVERED_not_deferred(tmp_path, capsys):
    """Only BUSY defers. An agent stopped on a question is precisely who a
    coordinator needs waking for — deferring it would hold the event until the
    agent stopped being stuck, which is the thing that was never going to happen
    on its own."""
    reg = _reg(tmp_path)
    ev = FilesEvents(tmp_path / "events")
    ev.persist(to="maldoon", frm="ellie", reason=None, rose=False)
    stop_event._drain(ev, "maldoon", reg,
                      _Panes({"p-ellie"}, {"p-ellie": PICKER_SCREEN}), _ready,
                      _asks)
    out = capsys.readouterr()
    # _drain returns 0 either way — delivery is observable ONLY in what it emits,
    # so assert on the block decision itself and on the absence of the held-back
    # notice. An rc check here would pass whether or not the event was delivered.
    assert json.loads(out.out)["decision"] == "block"
    assert "held back" not in out.err


# --- the drain reads the DEPLOYMENT's backend, not files-only (aegis-tisp) ----

def test_plate_reader_follows_declared_beads_backend(tmp_path, monkeypatch):
    """On a beads-backed deployment the drain must read plates from beads. A
    files-only reader named every agent empty -> classify() saw all-IDLE and the
    coordinator was told to assign work to agents already holding deep hauls,
    every stop. shantytown.toml declares the backend; the reader must honour it."""
    root = tmp_path / ".shanty"; root.mkdir()
    (root / "shantytown.toml").write_text(
        '[env]\nSHANTY_BACKEND = "beads"\nSHANTY_BEADS_REPO = "/some/beads/repo"\n')

    seen = {}
    class _FakeItem:
        id, status = "aegis-haul1", "open"
    def _fake_br_plate(tracker, who, warn=None):
        # `warn` matches the real br.plate signature: an unreadable EXTRA store
        # degrades loudly through it instead of raising out of the drain
        # (aegis-r2isg seam). A fake that omits it stops matching the seam.
        seen["repo"] = tracker.repo; seen["who"] = who
        return _FakeItem()
    monkeypatch.setattr("shantytown.br.plate", _fake_br_plate)

    reader = stop_event._plate_reader(root)
    item = reader("billy")
    assert item is _FakeItem or item.id == "aegis-haul1", "did not read the beads plate"
    assert seen["repo"] == "/some/beads/repo", "ignored SHANTY_BEADS_REPO from toml"
    assert seen["who"] == "billy"


def test_plate_reader_defaults_to_files_when_undeclared(tmp_path):
    """No toml declaration (or an unset backend) keeps the built-in files default —
    the fix must not break a files-backed or unconfigured deployment."""
    root = tmp_path / ".shanty"; root.mkdir()
    (root / "items").mkdir()
    reader = stop_event._plate_reader(root)
    assert reader("nobody") is None            # empty files tracker, honest empty


# ---------------------------------------------------------------------------
# aegis-d1qko — the defer gate must have a CEILING.
# ---------------------------------------------------------------------------

def _age_event(tmp_path, ev_id: str, seconds: float) -> None:
    """Backdate one persisted event by `seconds`."""
    p = tmp_path / "events" / f"{ev_id}.json"
    d = json.loads(p.read_text())
    d["ts"] = time.time() - seconds
    p.write_text(json.dumps(d, indent=2, sort_keys=True))


def test_old_and_unstamped_busy_events_are_discarded_without_a_wake(tmp_path, capsys):
    reg = _reg(tmp_path)
    ev = FilesEvents(tmp_path / "events")
    for age in (0, 3600):
        persisted = ev.persist(to="maldoon", frm="ellie", reason=None, rose=False)
        p = tmp_path / "events" / f"{persisted.id}.json"
        d = json.loads(p.read_text())
        d["ts"] = 0 if age == 0 else __import__("time").time() - age
        p.write_text(json.dumps(d))
    stop_event._drain(ev, "maldoon", reg,
                      _Panes({"p-ellie"}, {"p-ellie": BUSY_SCREEN}), _ready)
    result = capsys.readouterr()
    assert result.out == ""
    assert "discarded 2 obsolete busy stop(s): ellie" in result.err
    assert ev.pending("maldoon") == []
    assert all(json.loads(p.read_text())["delivered"]
               for p in (tmp_path / "events").glob("ev-*.json"))


# --- aegis-jms5s8 item 2: re-probe a cannot-read before believing it -----------
# live_wiring returns None for two transient reasons (the tmux cmdline read came
# back empty; the settings file could not be read at that instant). A single
# sample of either raised `lead-unreachable` on a healthy lead — measured
# 2026-09-06, five times in one evening, malcolm -> wu, wu up and draining
# throughout. The retry removes the single-sample artefact and NOTHING else.

class _FlakyPanes(_Panes):
    """cmdline() fails the first `fail_n` times, then answers normally."""
    def __init__(self, up, fail_n, **kw):
        super().__init__(up, **kw)
        self.fail_n = fail_n
        self.calls = 0
    def cmdline(self, pane):
        self.calls += 1
        if self.calls <= self.fail_n:
            return None
        return DRAIN_CMDLINE


def test_a_transient_wiring_read_does_not_raise_a_rise(tmp_path):
    """The whole point: one failed read must not escalate a healthy lead."""
    panes = _FlakyPanes({"p-maldoon"}, fail_n=1)
    verdict = stop_event._lead_is_up(_reg(tmp_path), panes)("maldoon")
    assert bool(verdict) is True, verdict.detail
    assert panes.calls == 2, "should have re-probed exactly once after the miss"


def test_a_persistent_cannot_read_STILL_rises(tmp_path):
    """aegis-0v97 is NOT traded away. A wiring read that is still unreadable
    after every attempt is a genuine cannot-tell, and a live-but-deaf lead
    swallowing events silently is worse than a noisy rise."""
    panes = _FlakyPanes({"p-maldoon"}, fail_n=99)
    verdict = stop_event._lead_is_up(_reg(tmp_path), panes)("maldoon")
    assert bool(verdict) is False
    assert "UNVERIFIED" in verdict.detail
    assert "attempts" in verdict.detail, "a genuine cannot-tell must say how hard we looked"
    assert panes.calls == stop_event._WIRING_ATTEMPTS


def test_a_healthy_lead_is_probed_once(tmp_path):
    """The retry cost is paid ONLY on the failing path. A stop hook runs on every
    stop; adding latency to the common case would be a real regression."""
    panes = _FlakyPanes({"p-maldoon"}, fail_n=0)
    assert bool(stop_event._lead_is_up(_reg(tmp_path), panes)("maldoon")) is True
    assert panes.calls == 1


def test_a_down_lead_is_not_retried(tmp_path):
    """A missing pane will not appear in 150ms. Retrying it would add latency to
    the one case that is already correctly and immediately decided."""
    panes = _FlakyPanes(set(), fail_n=0)
    verdict = stop_event._lead_is_up(_reg(tmp_path), panes)("maldoon")
    assert bool(verdict) is False
    assert "DOWN" in verdict.detail and "restart" in verdict.detail
    assert panes.calls == 0, "the pane-existence check decides this before any wiring read"



def test_drain_leaves_new_stop_for_a_new_liveness_measurement(tmp_path, capsys, monkeypatch):
    reg = _reg(tmp_path)
    ev = FilesEvents(tmp_path / "events")
    ev.persist(to="maldoon", frm="ellie", reason=None, rose=False)
    created = []
    def liveness(*args, **kwargs):
        created.append(ev.persist(to="maldoon", frm="ellie", reason=None, rose=False))
        return "busy"
    monkeypatch.setattr(stop_event, "_liveness", liveness)
    stop_event._drain(ev, "maldoon", reg, _Panes({"p-ellie"}), _ready)
    assert capsys.readouterr().out == ""
    assert [e.id for e in ev.pending("maldoon")] == [created[0].id]



def test_unreadable_pane_preserves_urgent_and_ordinary_delivery(tmp_path, capsys, monkeypatch):
    reg = _reg(tmp_path)
    ev = FilesEvents(tmp_path / "events")
    ev.persist(to="maldoon", frm="ellie", reason=None, rose=False)
    ev.persist(to="maldoon", frm="other", reason="lead-unreachable", rose=True)
    looked = []
    def unreadable(*args, **kwargs):
        looked.append(args[3])
        raise OSError("pane read failed")
    monkeypatch.setattr(stop_event, "_liveness", unreadable)
    stop_event._drain(ev, "maldoon", reg, _Panes({"p-ellie"}), _ready)
    result = capsys.readouterr()
    assert json.loads(result.out)["decision"] == "block"
    assert "ROSE: lead-unreachable" in result.out
    assert "ellie stopped" in result.out
    assert set(looked) == {"ellie", "other"}, "both display probes should fail safely"
    assert ev.pending("maldoon") == []


def test_risen_picker_preserves_blocked_question_display(tmp_path, capsys):
    reg = _reg(tmp_path)
    ev = FilesEvents(tmp_path / 'events')
    ev.persist(to='maldoon', frm='ellie', reason='lead-unreachable', rose=True)
    stop_event._drain(ev, 'maldoon', reg,
        _Panes({'p-ellie'}, {'p-ellie': PICKER_SCREEN}), _ready, _asks)
    reason = json.loads(capsys.readouterr().out)['reason']
    assert 'BLOCKED ON A QUESTION' in reason and 'ROSE: lead-unreachable' in reason
    assert not _pending(tmp_path, 'maldoon')


def test_seeds_drain_incomplete_owner_read_is_unknown(tmp_path, monkeypatch):
    from shantytown.answer import Answer
    from shantytown import workflow
    from shantytown.protocols import Agent
    root = tmp_path / '.shanty'
    root.mkdir()
    (root / 'shantytown.toml').write_text('[env]\nSHANTY_BACKEND="seeds"\n')
    class FailedOwner:
        def plate_rows(self, who):
            return Answer.capped([], how='owner list', caveat='HTTP read failed')
    monkeypatch.setattr('shantytown.sd.br_like_tracker', lambda *a, **kw: FailedOwner())
    reader = stop_event._plate_reader(root, require_complete=True)
    with pytest.raises(RuntimeError, match='HTTP read failed'):
        reader('ellie')
    agents = [Agent('ellie', 'worker', 'hammond', 'p-ellie')]
    text = workflow.prioritize(workflow.classify(agents, _Panes({'p-ellie'}), reader)).render()
    assert 'PLATE UNKNOWN' in text
    assert 'assign work' not in text
    assert 'empty plate' not in text


def test_bound_job_turn_queues_without_controller_ledger_access(tmp_path, monkeypatch):
    from shantytown import job_launch, ephemeral
    from shantytown.stop_event import _ephemeral_bounds
    spec = {'principal': 'eph-task-123abc', 'root': str(tmp_path)}
    monkeypatch.setattr(job_launch, 'local_job', lambda: (spec, 'a' * 64))
    messages = []
    monkeypatch.setattr(job_launch, 'mailbox_call', lambda *a: messages.append(a))
    monkeypatch.setattr(ephemeral, 'on_stop', lambda *a: (_ for _ in ()).throw(AssertionError('ledger write')))
    assert _ephemeral_bounds(tmp_path, spec['principal'], 32, now=1) == 'queued'
    assert len(messages) == 1
    assert messages[0][:3] == (spec, 'a' * 64, 'submit')
    message = messages[0][3]
    assert message['kind'] == 'turn' and message['context_k'] == 32 and len(message['token']) == 64


def test_bound_turn_skips_shared_recovery_and_blocks_unacknowledged_receipt(tmp_path, monkeypatch, capsys):
    from shantytown import job_launch, stop_failure
    name = 'eph-task-123abc'
    spec = {'principal': name, 'root': str(tmp_path)}
    monkeypatch.setattr(job_launch, 'local_job', lambda: (spec, 'a' * 64))
    monkeypatch.setattr(stop_event, '_my_context_k', lambda *a: None)
    monkeypatch.setattr(stop_failure, 'clear_recovered',
                        lambda *a: (_ for _ in ()).throw(AssertionError('shared recovery write')))
    monkeypatch.setattr(job_launch, 'mailbox_call', lambda *a: None)
    assert stop_event._send(None, None, None, name, tmp_path) == 0
    monkeypatch.setattr(job_launch, 'mailbox_call',
                        lambda *a: (_ for _ in ()).throw(OSError('no acknowledgement')))
    assert stop_event._send(None, None, None, name, tmp_path) == 1
    assert json.loads(capsys.readouterr().out)['decision'] == 'block'


def test_protected_identity_failure_blocks_turn_before_ledger_fallback(tmp_path, monkeypatch, capsys):
    from shantytown import job_launch, ephemeral
    from shantytown.actor_identity import IdentityError
    monkeypatch.setattr(job_launch, 'local_job',
                        lambda: (_ for _ in ()).throw(IdentityError('binding unknown')))
    monkeypatch.setattr(ephemeral, 'on_stop',
                        lambda *a: (_ for _ in ()).throw(AssertionError('ledger fallback')))
    assert stop_event._ephemeral_bounds(tmp_path, 'eph-task-123abc', None) == 'unproved'
    assert json.loads(capsys.readouterr().out)['decision'] == 'block'


def test_protected_hook_uses_kernel_binding_without_controller_panes_or_holds(tmp_path, monkeypatch):
    from shantytown import job_launch, agent_hold
    spec = {'principal': 'eph-task-123abc', 'root': str(tmp_path)}
    monkeypatch.delenv('SHANTY_AGENT', raising=False)
    monkeypatch.setattr(job_launch, 'local_job', lambda: (spec, 'a' * 64))
    messages = []
    monkeypatch.setattr(job_launch, 'mailbox_call', lambda *a: messages.append(a))
    def forbidden(*a, **kw):
        raise AssertionError('controller surface used')
    monkeypatch.setattr(stop_event, 'Tmux', forbidden)
    monkeypatch.setattr(stop_event, 'FilesRegistry', forbidden)
    monkeypatch.setattr(agent_hold, 'finish_turn', forbidden)
    assert stop_event.main(['send']) == 0
    assert messages[0][3]['context_k'] is None  # no fabricated controller-pane measurement
    assert stop_event.main(['drain']) == 0
    assert stop_event.main(['haul']) == 0
    assert len(messages) == 1


def test_protected_hook_rejects_foreign_explicit_root(tmp_path, monkeypatch, capsys):
    from shantytown import job_launch
    spec = {'principal': 'eph-task-123abc', 'root': str(tmp_path)}
    monkeypatch.setattr(job_launch, 'local_job', lambda: (spec, 'a' * 64))
    monkeypatch.setattr(job_launch, 'mailbox_call',
                        lambda *a: (_ for _ in ()).throw(AssertionError('unexpected submit')))
    assert stop_event.main(['send', '--root', str(tmp_path / 'foreign')]) == 1
    assert json.loads(capsys.readouterr().out)['decision'] == 'block'


# ── a partial crew roster must be used AND said to be partial ───────────────────
def _workflow_capture(monkeypatch):
    from shantytown import workflow
    seen = {}

    def classify(agents, panes, plate, **_kw):
        seen["agents"] = [a.name for a in agents]
        return []
    monkeypatch.setattr(workflow, "classify", classify)
    monkeypatch.setattr(workflow, "fold_events", lambda c, e, **_kw: c)
    return seen


class _Card:
    def __init__(self, name, role="worker"):
        self.name, self.role = name, role


class _Roster:
    def __init__(self, answer):
        self._answer = answer

    def get(self, name):
        return _Card(name, "administrator")

    def all(self):
        if isinstance(self._answer, BaseException):
            raise self._answer
        return self._answer


def test_partial_roster_is_prioritized_and_flagged(monkeypatch, capsys):
    from shantytown.answer import Answer
    seen = _workflow_capture(monkeypatch)
    roster = Answer.capped([_Card("boss"), _Card("w1"), _Card("w2")],
                           how="test", caveat="cap 3 of 5")
    stop_event._compose_workflow(_Roster(roster), None, None, None, [], "boss")
    assert seen["agents"] == ["w1", "w2"]          # the cards read are still used
    err = capsys.readouterr().err
    assert "crew roster is PARTIAL" in err and "cap 3 of 5" in err


def test_complete_roster_has_no_partial_note(monkeypatch, capsys):
    from shantytown.answer import Answer
    seen = _workflow_capture(monkeypatch)
    roster = Answer.complete_read([_Card("boss"), _Card("w1")], how="test")
    stop_event._compose_workflow(_Roster(roster), None, None, None, [], "boss")
    assert seen["agents"] == ["w1"]
    assert "PARTIAL" not in capsys.readouterr().err


def test_unreadable_roster_says_events_only(monkeypatch, capsys):
    seen = _workflow_capture(monkeypatch)
    stop_event._compose_workflow(_Roster(OSError("gone")), None, None, None, [], "boss")
    assert seen["agents"] == []
    assert "crew registry UNREADABLE (OSError)" in capsys.readouterr().err
