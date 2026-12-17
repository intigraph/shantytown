"""Runtime launch composition — the anti-handoff seam from the launcher side.
shantytown #5 launch ruling (arnold's mail gt-wisp-gp9g2g).

The invariant under test: the composed command ALWAYS carries --settings, or it
is NOT composed at all. Plus the capability gate (a lead needs a runtime that can
deliver stop events to the model), with its positive control — a gate only ever
seen refusing, or only ever seen passing, has not been shown to work.
"""
from __future__ import annotations

import pytest

from shantytown.harness import Unsupported
from shantytown.protocols import Agent
from shantytown.runtime import (
    ClaudeRuntime, StoplessRuntime, CapabilityError, SettingsError, require_capability,
    HookSpec,
)
from shantytown.tmux import NullPanes


def _ok_settings(card):            # a resolver that always materializes
    return f"/etc/shanty/{card.role}.settings.json"


def _no_settings(card):            # a resolver that cannot materialize
    return None


# --- the invariant: --settings carried, or not composed at all --------------

def test_compose_CARRIES_settings():
    rt = ClaudeRuntime(NullPanes(), _ok_settings)
    launch = rt.compose(Agent(name="ellie", role="worker"))
    assert "--settings" in launch
    assert "/etc/shanty/worker.settings.json" in launch


def test_compose_REFUSES_when_settings_cannot_be_materialized():
    """The other half of the invariant: no settings -> RAISE, never a
    settings-less fallback launch."""
    rt = ClaudeRuntime(NullPanes(), _no_settings)
    with pytest.raises(SettingsError):
        rt.compose(Agent(name="ellie", role="worker"))


def test_compose_sets_SHANTY_AGENT_for_identity():
    """SHANTY_AGENT carries identity so `st prime` resolves the right agent."""
    rt = ClaudeRuntime(NullPanes(), _ok_settings)
    launch = rt.compose(Agent(name="malcolm", role="worker"))
    assert "SHANTY_AGENT=malcolm" in launch


def test_compose_carries_no_chrome():
    """--no-chrome is the prod 0-path fix: without it a first-run
    claude stops at a Chrome-consent prompt that blocks the ready UI, so st agent new's
    verify never sees live. Live-fire confirmed it goes straight to ready."""
    rt = ClaudeRuntime(NullPanes(), _ok_settings)
    launch = rt.compose(Agent(name="ellie", role="worker"))
    assert "--no-chrome" in launch


def test_compose_exports_BOBBIN_ROLE_so_the_guard_has_a_scope():
    """yupana's policy guard resolves its scope from --tenant, then BOBBIN_ROLE
    (yupana#20). Scopes live under [yupana.policy.scopes.<role>], so exporting the
    role per agent is what lets ONE hook registration serve every role. Without
    it the guard has no scope to enforce and every agent is effectively
    ungoverned — the guard would run and decide nothing."""
    rt = ClaudeRuntime(NullPanes(), _ok_settings)
    for role in ("worker", "lead", "administrator"):
        launch = rt.compose(Agent(name="x", role=role))
        assert f"BOBBIN_ROLE={role}" in launch, f"{role} launches with no policy scope"


def test_compose_exports_SHANTY_ROOT_so_a_stale_hook_still_finds_the_store():
    """The belt to --settings' braces.

    --settings is read ONCE, at launch. When the Stop hook was corrected on disk
    to carry an absolute --root, every already-running agent kept the OLD
    unrooted command — and stop_event's last-resort default is cwd/.shanty,
    resolved against the agent's own workspace, which has none. Measured on
    kelly: `no such agent: kelly (looked in .../crew/kelly/.shanty/crew/
    kelly.json)`. The agent looked up and worked fine; only its stop events
    vanished, leaving the administrator deaf to it.

    stop_event resolves `--root`, else $SHANTY_ROOT, else cwd/.shanty — and the
    ENV is read when the hook RUNS, not snapshotted at launch. So exporting the
    root means a hook that lost its --root still lands in the right store.
    """
    rt = ClaudeRuntime(NullPanes(), _ok_settings, root="/srv/shanty/.shanty")
    launch = rt.compose(Agent(name="kelly", role="worker"))
    assert "SHANTY_ROOT=/srv/shanty/.shanty" in launch
    # ...and it must precede the binary, i.e. be an env export for the launch,
    # not an argument to claude.
    assert launch.index("SHANTY_ROOT=") < launch.index("claude ")


def test_compose_omits_SHANTY_ROOT_when_the_runtime_has_no_root():
    """No root known -> export nothing. An empty or invented SHANTY_ROOT would be
    WORSE than absent: stop_event would trust it and write into a store that does
    not exist, instead of falling through to its documented cwd default."""
    rt = ClaudeRuntime(NullPanes(), _ok_settings)
    launch = rt.compose(Agent(name="kelly", role="worker"))
    assert "SHANTY_ROOT" not in launch


def test_compose_enables_remote_control_BY_DEFAULT(monkeypatch):
    """Remote Control is on for every agent, named after the agent (the operator
    2026-07-19). A fleet you cannot reach is a fleet you cannot run: a crew
    session sat unreachable for a day with an unsubmitted prompt in its input
    line and no way to drive it from outside. Default, not opt-in — the agent you
    forgot to enable it on is exactly the one you will need to reach."""
    monkeypatch.delenv("SHANTY_REMOTE_CONTROL", raising=False)
    rt = ClaudeRuntime(NullPanes(), _ok_settings)
    for name in ("ellie", "weaver"):
        launch = rt.compose(Agent(name=name, role="worker"))
        assert f"--remote-control {name}" in launch, (
            f"{name} would launch unreachable"
        )


def test_remote_control_is_a_deployment_decision(tmp_path):
    (tmp_path / "shantytown.toml").write_text(
        '[env]\nSHANTY_REMOTE_CONTROL = "false"\n')
    rt = ClaudeRuntime(NullPanes(), _ok_settings, root=tmp_path)
    assert "--remote-control" not in rt.compose(Agent(name="ellie", role="worker"))

    (tmp_path / "shantytown.toml").write_text(
        '[env]\nSHANTY_REMOTE_CONTROL = "true"\n')
    assert "--remote-control ellie" in rt.compose(Agent(name="ellie", role="worker"))


def test_invalid_remote_control_posture_refuses_launch(tmp_path):
    (tmp_path / "shantytown.toml").write_text(
        '[env]\nSHANTY_REMOTE_CONTROL = "sometimes"\n')
    rt = ClaudeRuntime(NullPanes(), _ok_settings, root=tmp_path)
    with pytest.raises(Unsupported, match="external-relay posture"):
        rt.compose(Agent(name="ellie", role="worker"))


# --- the capability gate, BOTH outcomes (the positive control matters) ------

def test_lead_on_claude_PASSES():
    """Positive control: the gate must OPEN for a runtime that has the capability,
    or it blocks everything and proves nothing."""
    rt = ClaudeRuntime(NullPanes(), _ok_settings)
    launch = rt.compose(Agent(name="maldoon", role="lead"))
    assert "--settings" in launch          # composed, not refused


def test_lead_on_a_stopless_runtime_REFUSES():
    """codex declares no blocking stop hooks -> a lead cannot be hosted -> refuse,
    write nothing, launch nothing (adapters.md)."""
    rt = StoplessRuntime(NullPanes(), _ok_settings)
    with pytest.raises(CapabilityError, match="blocking stop hooks"):
        rt.compose(Agent(name="maldoon", role="lead"))


def test_administrator_on_a_stopless_runtime_REFUSES():
    """An administrator also receives risen stop events (tier.route_stop), so it
    needs the same delivery capability."""
    rt = StoplessRuntime(NullPanes(), _ok_settings)
    with pytest.raises(CapabilityError):
        rt.compose(Agent(name="hammond", role="administrator"))


def test_worker_on_a_stopless_runtime_is_FINE():
    """A program that cannot deliver stop events can still host workers — the
    gate is role-specific, not a blanket ban."""
    rt = StoplessRuntime(NullPanes(), _ok_settings)
    launch = rt.compose(Agent(name="ellie", role="worker"))
    assert "stopless" in launch and "--settings" in launch


def test_capability_gate_keys_on_declaration_not_name():
    """require_capability trusts hooks(), not a hardcoded name — a runtime that
    DECLARES blocking_stop passes even if it isn't claude."""
    class _CapableOther:
        name = "opencode"
        def hooks(self, card): return HookSpec(blocking_stop=True)
    require_capability(_CapableOther(), Agent(name="x", role="lead"))   # must not raise


# --- start() is the seam: compose THEN deliver through Panes ----------------

def test_start_sends_the_composed_launch_through_panes():
    panes = NullPanes()
    rt = ClaudeRuntime(panes, _ok_settings)
    rt.start(Agent(name="ellie", role="worker"), "crew-ellie")
    assert len(panes.sent) == 1
    pane, text = panes.sent[0]
    assert pane == "crew-ellie"
    assert "SHANTY_AGENT=ellie" in text and "--settings" in text


def test_start_REFUSES_before_sending_when_settings_missing():
    """A refusal must launch NOTHING — no send may happen."""
    panes = NullPanes()
    rt = ClaudeRuntime(panes, _no_settings)
    with pytest.raises(SettingsError):
        rt.start(Agent(name="ellie", role="worker"), "crew-ellie")
    assert panes.sent == [], "refused compose must not have sent anything"


# --- is_live: the process-verify predicate, both outcomes -------------------

def test_is_live_true_on_the_real_ready_ui():
    """The markers are the ONES OBSERVED against real claude v2.1.214 (live-fire
    live-fire): the version banner and the '? for shortcuts' status line."""
    rt = ClaudeRuntime(NullPanes(), _ok_settings)
    assert rt.is_live(" ▐▛███▜▌   Claude Code v2.1.214\n  ⏸ manual mode on · ? for shortcuts")


def test_is_live_false_on_a_bare_shell():
    rt = ClaudeRuntime(NullPanes(), _ok_settings)
    assert not rt.is_live("user@host:~/x$ ")


def test_is_live_false_on_a_failed_launch():
    """The negative control that matters: a launch that errored is NOT live."""
    rt = ClaudeRuntime(NullPanes(), _ok_settings)
    assert not rt.is_live("claude: command not found")


def test_is_live_false_on_the_old_hallucinated_marker():
    """'Welcome to Claude Code' was a GUESS that never appears — it must NOT be
    treated as live (a marker never observed passing is not a marker)."""
    rt = ClaudeRuntime(NullPanes(), _ok_settings)
    assert not rt.is_live("Welcome to Claude Code")


def test_consent_prompt_is_waiting_not_live():
    """A first-run consent screen is a THIRD state: not live, not failed. Live-fire
    live-fire found this is exactly why the original st agent new returned 2."""
    rt = ClaudeRuntime(NullPanes(), _ok_settings)
    screen = "  Claude in Chrome extension detected\n  ❯ 1. Yes  2. No, keep browser tools off"
    assert rt.waiting_for_human(screen)
    assert not rt.is_live(screen), "a consent prompt must not read as live"


# --- prod launch config: workspace cwd + per-agent bypass-permissions (pilot) ---

def test_compose_launches_in_the_agent_workspace():
    """cd to the workspace so Claude Code auto-loads the agent's .mcp.json +
    CLAUDE.md — the launcher never reads their secret contents."""
    rt = ClaudeRuntime(NullPanes(), _ok_settings)
    launch = rt.compose(Agent(name="ellie", role="worker",
                              workspace="/home/user/agents/ellie"))
    assert launch.startswith("cd /home/user/agents/ellie && ")
    assert "SHANTY_AGENT=ellie" in launch and "--settings" in launch


def test_compose_adds_skip_permissions_only_when_dangerous():
    rt = ClaudeRuntime(NullPanes(), _ok_settings)
    safe = rt.compose(Agent(name="ellie", role="worker"))
    assert "--dangerously-skip-permissions" not in safe          # default: off
    danger = rt.compose(Agent(name="ellie", role="worker", dangerous=True))
    assert "--dangerously-skip-permissions" in danger            # opt-in only


def test_dangerous_is_per_agent_not_global():
    """One agent's dangerous flag must not leak to another."""
    rt = ClaudeRuntime(NullPanes(), _ok_settings)
    assert "--dangerously-skip-permissions" not in rt.compose(Agent(name="grant", role="worker"))
