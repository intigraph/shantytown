"""Claude Code replaces its "(shift+tab to cycle)" hint with a count while
background work runs. No ready marker knew that footer, so an agent whose turn
had ended read `?` on every look, and one such pane voided the whole idle count.

All panes are made up; only the footer's shape is the runtime's.
"""
from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

from shantytown import busy_wait, cli, feed_check, idle_work, launchable, notify, stop_event, triage
from shantytown.protocols import Agent
from shantytown.runtime import ClaudeRuntime
from shantytown.tmux import NullPanes
from test_shells import _Args, _Panes, _roster

RULE = "─" * 80
TASKS = "  ⏵⏵ bypass permissions on · 12 background tasks · ↓ to manage"
SHELL = "  ⏵⏵ bypass permissions on · 1 shell · ↓ to manage"
SHELLS = "  ⏵⏵ bypass permissions on · 6 shells · ↓ to manage"
QUIET = "  ⏵⏵ bypass permissions on (shift+tab to cycle) · ← for agents"
UNKNOWN_FOOTER = "  a footer nobody has measured"
NOTICES = ("\n                                        ✔ Update installed · Restart to update"
           "\n                                                                           /rc")
SATURATED = "\n                                        new task? /clear to save 678.8k tokens"
RUNTIME = ClaudeRuntime(NullPanes(), lambda *a: None)


def pane(footer, *, box="❯ ", above="● All done."):
    return f"{above}\n\n{RULE}\n{box}\n{RULE}\n{footer}\n"


def ready(screen):
    return RUNTIME.shows_ready_ui(triage.strip_attrs(screen))


def verdict(screen):
    return triage.work_state(screen, ready(screen))


# --- the footer is the ready sign -------------------------------------------

@pytest.mark.parametrize("footer,count", [(TASKS, 12), (SHELL, 1), (SHELLS, 6)])
@pytest.mark.parametrize("extra", [
    "", NOTICES, "                /rc", "      1% until auto-compact", "\n" * 12])
def test_an_ended_turn_with_background_work_is_idle_and_counted(footer, count, extra):
    screen = pane(footer + extra)
    assert verdict(screen) == triage.IDLE
    assert triage.running_shells(screen) == count


@pytest.mark.parametrize("mode", [
    "⏵⏵ bypass permissions on", "⏵⏵ accept edits on", "⏵⏵ auto mode on",
    "⏵⏵ don't ask on", "⏸ plan mode on", "⏸ manual mode on", "bypass permissions on"])
def test_every_permission_mode_that_draws_the_line(mode):
    assert verdict(pane(f"  {mode} · 2 shells · ↓ to manage")) == triage.IDLE
    assert verdict(pane(f"  {mode} · 1 background task · ↓ to manage")) == triage.IDLE


def test_a_coloured_capture_reads_the_same():
    footer = " ".join(f"\x1b[38;5;246m{word}\x1b[39m" for word in SHELLS.strip().split(" "))
    assert verdict(pane("  " + footer)) == triage.IDLE


@pytest.mark.parametrize("footer", [
    "  ⏵⏵ bypass permissions on · 6 shells · esc to interrupt · ↓ to manage",
    "  ⏵⏵ auto mode on · 7 background tasks · ⧉ A made-up page · esc to interrupt · ↓ to manage",
    "  ⏵⏵ bypass permissions on · 1 shell · esc to interrupt · ← for agents · ↓ to…"])
def test_a_turn_in_flight_stays_busy(footer):
    assert verdict(pane(footer)) == triage.BUSY


def test_an_open_page_title_before_the_arrow():
    assert verdict(pane(TASKS.replace("↓", "⧉ A made-up page · ↓"))) == triage.IDLE


# --- a cut line ---------------------------------------------------------------

@pytest.mark.parametrize("n", range(1, len("↓ to manage")))
def test_a_cut_line_that_still_shows_the_arrow_is_idle(n):
    footer = TASKS.replace("↓ to manage", "↓ to manage"[:n] + "…")
    assert verdict(pane(footer)) == triage.IDLE
    assert triage.running_shells(pane(footer)) == 12


@pytest.mark.parametrize("footer", [
    "  ⏵⏵ bypass permissions on · 12 background ta…",
    "  ⏵⏵ bypass permissions on · 12 background tasks…",
    "  ⏵⏵ bypass permissions on · 1 shell · …",
    "  ⏵⏵ bypass permissions on · 1 shell · esc to inte…",
    "  ⏵⏵ bypass permissions on · 1 shell · ⧉ A made-up pa…"])
def test_a_line_cut_before_the_arrow_may_hide_a_turn_so_it_stays_unsure(footer):
    assert verdict(pane(footer)) == triage.UNSURE


# --- the words somewhere else ---------------------------------------------------

@pytest.mark.parametrize("line", [TASKS, SHELL, SHELLS])
def test_the_words_outside_the_footer_do_not_count(line):
    for screen in (
            pane(UNKNOWN_FOOTER, above=f"● The footer was:\n{line}"),      # an answer
            pane(UNKNOWN_FOOTER, box=f"❯ why does it say\n{line}"),        # typed text
            f"● The footer was:\n{RULE}\n{line}\n\n❯ \n{UNKNOWN_FOOTER}\n",
            f"● The footer was:\n{line}\n",                               # no composer
            pane(f"  I saw{line} there")):
        assert not ready(screen), screen


@pytest.mark.parametrize("divider", ["", f"{RULE}\n"], ids=["plain", "rule"])
def test_a_capture_ending_in_a_quoted_footer_stays_unclear(divider):
    screen = f"❯ Show the footer\n● Example follows\n{divider}{TASKS}"
    assert not ready(screen)
    assert verdict(screen) == triage.UNSURE


def test_blank_rows_between_composer_and_footer():
    assert ready(f"❯ \n  \n\n{SHELL}")
    assert ready(pane("\n  \n" + SHELL, box="❯ first line\n  second line\n  third line"))


def test_this_projects_own_source_does_not_count():
    import inspect
    from shantytown import runtime
    rows = inspect.getsource(runtime).splitlines()
    at = [i for i, row in enumerate(rows) if "↓ to manage" in row]
    assert at
    for i in at:
        assert not RUNTIME._background_footer("\n".join(rows[max(0, i - 30):i + 1]))


@pytest.mark.parametrize("after", [
    "user@host:~$ ", "Killed\nuser@host:~$ ", "Segmentation fault (core dumped)\n$ "])
def test_a_crashed_runtime_and_a_bare_shell_stay_unsure(after):
    assert verdict(pane(SHELLS) + after) == triage.UNSURE
    assert verdict(after) == triage.UNSURE


# --- every reader ---------------------------------------------------------------
# The reference is the footer st already knew, for the same agent.

@pytest.mark.parametrize("box,expected", [
    ("❯ ", triage.IDLE),
    ("❯ \x1b[2ma suggestion\x1b[0m", triage.IDLE),
    ("\x1b[32m❯\x1b[0m typed, not sent", triage.QUEUED),
    ("❯ text without attributes", triage.UNSURE)])
def test_the_input_box_is_judged_as_under_the_old_footer(box, expected):
    assert verdict(pane(TASKS, box=box)) == verdict(pane(QUIET, box=box)) == expected


def test_a_blocking_question_and_a_dead_login_still_win():
    screen = pane(TASKS)
    assert triage.work_state(screen, ready(screen), awaiting=True) == triage.WAITING
    assert triage.work_state(screen, ready(screen), auth_dead=True) == triage.AUTH_DEAD


def test_stop_events_read_the_agent_as_idle():
    reg = SimpleNamespace(get=lambda name: Agent(name=name, role="worker", pane="p-ada"))
    assert stop_event._liveness(reg, _Panes({"p-ada": pane(TASKS)}), RUNTIME.shows_ready_ui,
                                "ada") == triage.IDLE


def test_the_roster_shows_the_work_and_the_posture(tmp_path, monkeypatch, capsys):
    root = _roster(tmp_path, {"ada": "p-ada"})
    monkeypatch.setattr(cli, "Tmux", lambda *_a, **_k: _Panes({"p-ada": pane(TASKS)}))
    assert cli._cmd_crew(_Args(root)) == cli.OK
    out = capsys.readouterr().out
    assert "idle+12sh" in out and "1 free: ada" in out
    assert launchable.observed_posture(pane(TASKS), True) == launchable.BYPASS


def test_the_idle_count_is_complete(tmp_path, monkeypatch):
    """The page this fixes: one such pane made the whole count unknown."""
    settings = tmp_path / "worker.settings.json"
    settings.write_text(json.dumps({"hooks": {"Stop": [{"hooks": [
        {"type": "command", "command": "python -m shantytown.stop_event send"}]}]}}))
    monkeypatch.setattr(busy_wait, "workers", lambda *a, **k: set())
    monkeypatch.setattr(idle_work.time, "sleep", lambda s: pytest.fail("needed a second look"))
    panes = _Panes({"p-ada": pane(TASKS), "p-bob": pane(QUIET),
                    "p-cyd": pane(SHELLS.replace("↓", "esc to interrupt · ↓"))})
    panes.cmdline = lambda name: f"claude --settings {settings}"
    cards = [Agent(name=n, role="worker", pane=f"p-{n}") for n in ("ada", "bob", "cyd")]
    reg = SimpleNamespace(all=lambda: SimpleNamespace(exact=lambda: cards))
    looks = idle_work.PaneLooks(tmp_path)
    assert feed_check.free_feedable_workers(
        reg, panes, RUNTIME, strict=True, looks=looks) == ["ada", "bob"]
    assert looks.unknown == {}


@pytest.mark.parametrize("footer,count", [(TASKS, 12), (SHELLS, 6)])
@pytest.mark.parametrize("cut", [False, True])
def test_no_process_is_replaced_under_background_work(tmp_path, footer, count, cut, monkeypatch):
    """Now that the pane is readable, only the count protects the work."""
    monkeypatch.setattr(_Panes, "cmdline", lambda self, session: "claude --settings /s/worker.settings.json")
    if cut:
        footer = footer.replace("to manage", "to man…")
    screen = pane(footer + SATURATED)
    assert verdict(screen) == triage.SATURATED
    card = Agent(name="ada", role="worker", pane="p-ada")
    read = notify.agent_states([card], _Panes({"p-ada": screen}), RUNTIME)["ada"]
    assert (read.state, read.shells) == (triage.SATURATED, count)
    refusal = cli._automatic_cycle_refusal(card, "p-ada", _Panes({"p-ada": screen}),
                                           RUNTIME, tmp_path)
    assert refusal == f"{count} background shell(s) still running"
    assert cli._automatic_cycle_refusal(card, "p-ada", _Panes({"p-ada": pane(QUIET)}),
                                        RUNTIME, tmp_path) == ""


def test_a_launch_is_seen_live_but_a_failed_one_is_not(monkeypatch):
    monkeypatch.setattr(cli, "_LIVE_DELAY", 0)
    assert cli._observe_live(RUNTIME, _Panes({"p": pane(SHELL)}), "p")
    assert not cli._observe_live(RUNTIME, _Panes({"p": "bash: claude: command not found\n$ "}), "p")
    assert not cli._observe_live(RUNTIME, _Panes({"p": pane(SHELL) + "Killed\n$ "}), "p")


def test_dispatch_already_sent_to_such_a_pane_and_now_reports_the_work():
    decision = triage.triage(NullPanes(screen=pane(TASKS)), "p", "new work")
    assert decision.action is triage.Action.NUDGE
    assert decision.inputs["shells"] == 12
