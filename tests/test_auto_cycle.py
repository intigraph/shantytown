"""tend PERFORMS the cycle for a deep, checkpointed, idle agent (aegis-zl7jwm).

Operator 2026-10-07: "actually cycle agents when context is deep." Each arm below
is one condition the AutoCycler must hold before it requests a cycle. A cycle
destroys whatever was not saved, so every refusal is pinned as well as the
acceptance.
"""
import json

from shantytown import cycle as cycle_mod
from shantytown.notify import AutoCycler, auto_cycle_enabled
from shantytown.protocols import Agent

from test_cycle import BUSY, IDLE, _Runtime, _saturated_pane


class _Panes:
    def __init__(self, screens):
        self.screens = dict(screens)
        self.sent = []

    def exists(self, pane):
        return pane in self.screens

    def capture(self, pane, history=0, attrs=False):
        return self.screens[pane]


class _Clock:
    def __init__(self, t=1_800_000_000.0):
        self.t = t

    def __call__(self):
        return self.t


def _iso(t):
    from datetime import datetime, timezone
    return datetime.fromtimestamp(t, tz=timezone.utc).isoformat()


AGENTS = [Agent(name="kelly", role="worker", pane="p-kelly")]


def _world(tmp_path, screen, *, prompted="saturated", comments=None,
           anchor="aegis-plate", clock=None):
    root = tmp_path
    (root / "notify").mkdir(exist_ok=True)
    (root / "notify" / "cycling.json").write_text(
        json.dumps({"kelly": prompted} if prompted else {}))
    panes = _Panes({"p-kelly": screen})
    reqs = cycle_mod.Requests(root)
    pushed = []
    store = {"comments": list(comments or [])}

    def push(reg, p, agent, msg):
        pushed.append((agent, msg))
        return agent

    def get_comments(bead):
        if isinstance(store["comments"], Exception):
            raise store["comments"]
        return store["comments"]

    clock = clock or _Clock()
    ac = AutoCycler(root, panes, anchor=lambda w: anchor,
                    comments=get_comments, requests=reqs, push=push, now=clock)
    return ac, panes, reqs, pushed, store, clock


def _sweep(ac):
    return ac.sweep(AGENTS, _Runtime())


def test_checkpointed_saturated_agent_gets_an_auto_request_on_the_second_sweep(tmp_path):
    ac, panes, reqs, pushed, store, clock = _world(tmp_path, _saturated_pane(646.0))
    assert _sweep(ac) == [], "first sight starts the clock; the agent gets its turn"
    clock.t += 300
    store["comments"] = [{"author": "kelly", "created_at": _iso(clock.t - 60)}]
    assert _sweep(ac) == ["kelly"]
    rec = reqs.pending()["kelly"]
    assert rec["auto"] is True and rec["checkpoint_bead"] == "aegis-plate"
    assert "646k" in rec["checkpoint"]


def test_a_comment_from_BEFORE_the_prompt_is_not_a_checkpoint(tmp_path):
    clock = _Clock()
    ac, panes, reqs, pushed, store, _ = _world(
        tmp_path, _saturated_pane(646.0), clock=clock,
        comments=[{"author": "kelly", "created_at": _iso(clock.t - 3600)}])
    _sweep(ac)
    clock.t += 300
    assert _sweep(ac) == []
    assert reqs.pending() == {}
    assert len(pushed) == 1 and "aegis-plate" in pushed[0][1], \
        "the gate refusing must nudge the agent to write one, never skip silently"


def test_the_checkpoint_nudge_goes_once_per_episode(tmp_path):
    ac, panes, reqs, pushed, store, clock = _world(tmp_path, _saturated_pane(646.0))
    for _ in range(4):
        _sweep(ac)
        clock.t += 300
    assert len(pushed) == 1


def test_someone_elses_comment_is_not_the_agents_checkpoint(tmp_path):
    ac, panes, reqs, pushed, store, clock = _world(tmp_path, _saturated_pane(646.0))
    _sweep(ac)
    clock.t += 300
    store["comments"] = [{"author": "sattler", "created_at": _iso(clock.t)}]
    assert _sweep(ac) == []


def test_a_busy_agent_is_never_requested(tmp_path):
    ac, panes, reqs, pushed, store, clock = _world(tmp_path, BUSY)
    store["comments"] = [{"author": "kelly", "created_at": _iso(clock.t + 10)}]
    for _ in range(3):
        _sweep(ac)
        clock.t += 300
    assert reqs.pending() == {} and pushed == []


def test_an_agent_the_driver_has_not_prompted_or_holds_dark_is_left_alone(tmp_path):
    for ledger in (None, "dark", "prehandoff"):
        ac, panes, reqs, pushed, store, clock = _world(
            tmp_path, _saturated_pane(646.0), prompted=ledger)
        store["comments"] = [{"author": "kelly", "created_at": _iso(clock.t + 10)}]
        _sweep(ac)
        clock.t += 300
        assert _sweep(ac) == [], ledger
        (tmp_path / "notify" / "auto-cycle.json").unlink(missing_ok=True)


def test_unreadable_comments_never_cycle(tmp_path):
    ac, panes, reqs, pushed, store, clock = _world(tmp_path, _saturated_pane(646.0))
    _sweep(ac)
    clock.t += 300
    store["comments"] = RuntimeError("store down")
    assert _sweep(ac) == [] and reqs.pending() == {} and pushed == []


def test_no_plate_bead_never_cycles(tmp_path):
    ac, panes, reqs, pushed, store, clock = _world(
        tmp_path, _saturated_pane(646.0), anchor="")
    _sweep(ac)
    clock.t += 300
    assert _sweep(ac) == [] and reqs.pending() == {}


def test_dropping_under_the_line_withdraws_the_auto_request_and_rearms(tmp_path):
    ac, panes, reqs, pushed, store, clock = _world(tmp_path, _saturated_pane(646.0))
    _sweep(ac)
    clock.t += 300
    store["comments"] = [{"author": "kelly", "created_at": _iso(clock.t)}]
    assert _sweep(ac) == ["kelly"]
    panes.screens["p-kelly"] = _saturated_pane(40.0)       # it cycled itself
    _sweep(ac)
    assert reqs.pending() == {}, "a self-cleared agent must not be cycled twice"
    assert json.loads((tmp_path / "notify" / "auto-cycle.json").read_text()) == {}


def test_an_agents_own_request_is_never_withdrawn(tmp_path):
    ac, panes, reqs, pushed, store, clock = _world(tmp_path, _saturated_pane(646.0))
    _sweep(ac)
    reqs.request("kelly", "my own checkpoint")
    panes.screens["p-kelly"] = _saturated_pane(40.0)
    _sweep(ac)
    assert "kelly" in reqs.pending()


def test_unreadable_depth_keeps_the_episode(tmp_path):
    ac, panes, reqs, pushed, store, clock = _world(tmp_path, _saturated_pane(646.0))
    _sweep(ac)
    panes.screens["p-kelly"] = BUSY          # depth unreadable while busy
    _sweep(ac)
    assert "kelly" in json.loads((tmp_path / "notify" / "auto-cycle.json").read_text())


def test_the_kill_switch(monkeypatch):
    for off in ("0", "off", "FALSE", "no"):
        monkeypatch.setenv("SHANTY_AUTO_CYCLE", off)
        assert not auto_cycle_enabled()
    monkeypatch.delenv("SHANTY_AUTO_CYCLE")
    assert auto_cycle_enabled()


# --- tend serves an auto request only at a turn boundary --------------------

import pytest  # noqa: E402

from shantytown import cli  # noqa: E402


def _tend(tmp_path, monkeypatch, screen):
    from tests.test_tend import _Args, _Panes as _TPanes, _roster
    _roster(tmp_path, {"worker": {"role": "worker", "pane": "p-worker"}})
    monkeypatch.setattr(cli, "Tmux", lambda *_a, **_k: _TPanes(
        screens={"p-worker": screen}, live={"p-worker"}))
    seen = []
    monkeypatch.setattr(cli, "_cmd_cycle", lambda ns: seen.append(ns) or cli.OK)
    cli._tend_once(_Args(tmp_path, backend="files"))
    return [ns.agent for ns in seen]


@pytest.mark.parametrize("screen,served", [
    (_saturated_pane(646.0), True), (IDLE, True), (BUSY, False)])
def test_tend_serves_an_auto_request_only_while_idle(tmp_path, monkeypatch,
                                                     screen, served):
    cycle_mod.Requests(tmp_path).request("worker", "auto", auto=True)
    assert ("worker" in _tend(tmp_path, monkeypatch, screen)) is served


def test_tend_still_serves_an_agents_own_request_while_busy(tmp_path, monkeypatch):
    """The agent asked; its own request keeps today's behaviour."""
    cycle_mod.Requests(tmp_path).request("worker", "mine")
    assert "worker" in _tend(tmp_path, monkeypatch, BUSY)


# --- sattler review of #145: shells, check-then-act, double serve ------------

SHELL_IDLE = ("❯ \n                  new task? /clear to save 646.0k tokens\n"
              "  ⏵⏵ bypass permissions on (shift+tab to cycle) · 1 shell · ← for agents")


def test_a_running_background_shell_is_never_auto_cycled(tmp_path):
    from shantytown import triage
    assert triage.running_shells(SHELL_IDLE) == 1, "fixture must show a shell"
    ac, panes, reqs, pushed, store, clock = _world(tmp_path, SHELL_IDLE)
    store["comments"] = [{"author": "kelly", "created_at": _iso(clock.t + 10)}]
    for _ in range(3):
        _sweep(ac)
        clock.t += 300
    assert reqs.pending() == {}


class _LivePanes:
    """A pane whose screen changes between reads: the check-then-act window."""
    def __init__(self, screens):
        self._screens = list(screens)

    def cmdline(self, pane):
        return "claude --settings /s/worker.settings.json"

    def exists(self, pane):
        return True

    def capture(self, pane, history=0, attrs=False):
        return self._screens.pop(0) if len(self._screens) > 1 else self._screens[0]


def _locked_world(tmp_path, monkeypatch, screens):
    from types import SimpleNamespace
    import argparse as ap
    cycle_mod.Requests(tmp_path).request("kelly", "auto", auto=True)
    performed = []
    monkeypatch.setattr(cli, "_cycle_stop_refusal", lambda a, n: "" if n in
                        cycle_mod.Requests(tmp_path).pending() else "cycle request cancelled")
    monkeypatch.setattr(cli, "_perform_cycle_locked", lambda *a, **k:
                        performed.append(a[6].mode) or (cli.OK, a[6].mode))
    monkeypatch.setattr(cli, "_foreign_session_refusal", lambda *a, **k: None)
    card = Agent(name="kelly", role="worker", pane="p-kelly")
    a = ap.Namespace(root=str(tmp_path), _automatic_cycle=True, no_in_place=False)
    plan = cycle_mod.Plan(cycle_mod.SOFT, "planned while idle")
    return a, card, _LivePanes(screens), plan, performed


def test_an_agent_that_went_busy_after_the_plan_is_refused_not_respawned(tmp_path, monkeypatch):
    a, card, panes, plan, performed = _locked_world(tmp_path, monkeypatch, [BUSY])
    rc, _ = cli._perform_cycle(a, card, "kelly", "p-kelly", panes, _Runtime(), plan, None)
    assert rc == cli.REFUSED and performed == []
    assert "kelly" in cycle_mod.Requests(tmp_path).pending(), "must stay pending"


def test_the_plan_is_recomputed_from_the_locked_read(tmp_path, monkeypatch):
    a, card, panes, _, performed = _locked_world(tmp_path, monkeypatch,
                                                 [_saturated_pane(646.0)])
    stale = cycle_mod.Plan(cycle_mod.RESPAWN, "stale plan from before the lock")
    rc, _ = cli._perform_cycle(a, card, "kelly", "p-kelly", panes, _Runtime(), stale, None)
    assert rc == cli.OK and performed == [cycle_mod.SOFT]


def test_a_second_server_after_success_stands_down(tmp_path, monkeypatch):
    a, card, panes, plan, performed = _locked_world(tmp_path, monkeypatch,
                                                    [_saturated_pane(646.0)])
    args = (a, card, "kelly", "p-kelly", panes, _Runtime(), plan, None)
    assert cli._perform_cycle(*args)[0] == cli.OK
    assert cli._perform_cycle(*args)[0] == cli.REFUSED, "double serve"
    assert performed == [cycle_mod.SOFT]


def test_a_down_agent_is_still_relaunched_automatically(tmp_path, monkeypatch):
    a, card, _, plan, performed = _locked_world(tmp_path, monkeypatch, [IDLE])
    gone = type("P", (), {"exists": lambda s, p: False})()
    relaunch = cycle_mod.Plan(cycle_mod.RELAUNCH, "no live session")
    monkeypatch.setattr(cli, "_cycle_plan", lambda *a, **k: relaunch)
    rc, _ = cli._perform_cycle(a, card, "kelly", "p-kelly", gone, _Runtime(), relaunch, None)
    assert rc == cli.OK and performed == [cycle_mod.RELAUNCH]


# --- sattler re-review: zero must be POSITIVELY visible ----------------------

from shantytown.notify import unattended_shell_block  # noqa: E402

CODEX_BG = "• Waiting for background terminal (2m 53s • esc to interrupt)\n› \n"


def test_shell_block_policy_per_harness():
    assert unattended_shell_block("x · 2 shells · y", "claude").startswith("2 ")
    assert unattended_shell_block("idle prompt, no count", "claude") == "", \
        "claude prints a count whenever a shell exists, so silence is zero"
    assert "cannot be read" in unattended_shell_block("idle prompt", "codex")
    assert "cannot be read" in unattended_shell_block("idle prompt", None)
    assert "background terminal" in unattended_shell_block(CODEX_BG, "codex")
    assert "background terminal" in unattended_shell_block(CODEX_BG, "claude")


def test_a_codex_agent_with_no_visible_zero_is_never_auto_cycled(tmp_path):
    clock = _Clock()
    root = tmp_path
    (root / "notify").mkdir()
    (root / "notify" / "cycling.json").write_text(json.dumps({"kelly": "saturated"}))
    reqs = cycle_mod.Requests(root)
    ac = AutoCycler(root, _Panes({"p-kelly": _saturated_pane(646.0)}),
                    anchor=lambda w: "aegis-plate",
                    comments=lambda b: [{"author": "kelly", "created_at": _iso(clock.t + 10)}],
                    requests=reqs, push=lambda *a: "kelly", now=clock,
                    harness=lambda card: "codex")
    for _ in range(3):
        ac.sweep(AGENTS, _Runtime())
        clock.t += 300
    assert reqs.pending() == {}


def test_truncated_claude_footer_cannot_prove_zero_shells():
    for ending in ("…", "..."):
        screen = "❯ \n⏵⏵ bypass permissions on · esc to interrupt · ← for ag" + ending
        assert "truncated footer" in unattended_shell_block(screen, "claude")
        assert "truncated footer" in unattended_shell_block("\x1b[2m" + screen + "\x1b[0m\n\n", "claude")
    assert unattended_shell_block("❯ \n⏵⏵ bypass permissions on (shift+tab to cycle)", "claude") == ""
    assert "2 background" in unattended_shell_block("❯ \n⏵⏵ bypass permissions on · 2 shells · esc to interrupt · ← for ag…", "claude")


def test_truncated_claude_footer_falls_back_to_the_process_tree():
    """hammond 2026-11-06: a narrow tmux attach truncated an idle footer and the
    agent's own cycle request was refused for 50+ minutes. The process tree is
    the same fact without the width; None from it still refuses."""
    screen = "❯ \n⏵⏵ bypass permissions on · esc to interrupt · ← for ag…"
    assert unattended_shell_block(screen, "claude", process_shells=lambda: 0) == ""
    assert "1 background" in unattended_shell_block(screen, "claude", process_shells=lambda: 1)
    for unreadable in (lambda: None, lambda: -1, lambda: True):
        assert "truncated footer" in unattended_shell_block(screen, "claude", process_shells=unreadable)
    # A visible count still wins over the tree; codex never uses it.
    shown = "❯ \n⏵⏵ bypass permissions on · 2 shells · esc to interrupt · ← for ag…"
    assert "2 background" in unattended_shell_block(shown, "claude", process_shells=lambda: 0)
    assert "codex" in unattended_shell_block("❯ \n› for ag…", "codex", process_shells=lambda: 0)


def test_claude_shell_count_reads_only_snapshot_children(monkeypatch):
    from shantytown import claude_shells
    tree = {"100": ["101", "102"], "101": ["201", "202", "203"]}
    args = {"100": "-zsh", "101": "claude --settings x.json", "102": "caffeinate -i",
            "201": "/bin/zsh -c source /u/.claude/shell-snapshots/snapshot-zsh-1.sh && sleep 60",
            "202": "yupana serve", "203": "node mcp.js"}
    monkeypatch.setattr(claude_shells, "_children", lambda pid: tree.get(pid, []))
    monkeypatch.setattr(claude_shells, "_args", lambda pids: {p: args[p] for p in pids})
    assert claude_shells.count("100") == 1
    args["201"] = "yupana serve"
    assert claude_shells.count("100") == 0
    # Pane pid IS the runtime (gt shape).
    assert claude_shells.count("101") == 0
    # No runtime, two runtimes, or an unreadable step: could not look, not zero.
    args["101"] = "bash"
    assert claude_shells.count("100") is None
    args["101"] = args["102"] = "claude"
    assert claude_shells.count("100") is None
    monkeypatch.setattr(claude_shells, "_children", lambda pid: None)
    assert claude_shells.count("100") is None
    assert claude_shells.count(None) is None and claude_shells.count("x1") is None


@pytest.mark.parametrize("missing", ["100", "102"])
def test_incomplete_runtime_inventory_must_not_prove_zero(monkeypatch, missing):
    """wu's ST514 review: a pid that ps did not return could be the runtime or
    a second one, so a partial argv inventory must read None, never zero."""
    from shantytown import claude_shells
    tree = {"100": ["101", "102"], "101": []}
    argv = ({"100": "claude", "101": "claude", "102": "caffeinate"} if missing == "100"
            else {"100": "zsh", "101": "claude", "102": "claude"})
    monkeypatch.setattr(claude_shells, "_children", lambda pid: tree.get(pid, []))
    monkeypatch.setattr(claude_shells, "_args",
                        lambda pids: {p: argv[p] for p in pids if p != missing})
    assert claude_shells.count("100") is None


def test_checkpointed_agent_with_truncated_footer_is_not_auto_cycled(tmp_path):
    screen = _saturated_pane(646.0) + "\n⏵⏵ bypass permissions on · ← for ag…"
    ac, panes, reqs, pushed, store, clock = _world(tmp_path, screen)
    assert _sweep(ac) == []
    clock.t += 300
    store["comments"] = [{"author": "kelly", "created_at": _iso(clock.t - 60)}]
    assert _sweep(ac) == []
    assert reqs.pending() == {}
