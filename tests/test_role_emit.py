"""role set EMITS the settings.json — the content st agent new's --settings reads.
shantytown #6 (arnold's ruling). Closes the launch/hooks loop:
declaring a role writes its stop hooks in the SAME operation as the card, and
st agent new then finds the settings it refused for a moment ago.
"""
from __future__ import annotations
import json
import os
import sys
from pathlib import Path

import pytest

from shantytown import runtime
from shantytown import cli
from shantytown.cli import main, OK
from shantytown.runtime import settings_for_role
from shantytown.tmux import NullPanes


# --- the settings CONTENT per role (send / receive from the same fact) ----------

def _stop_commands(settings: dict) -> list[str]:
    hooks = settings["hooks"]["Stop"][0]["hooks"]
    return [h["command"] for h in hooks]


# The interpreter the EMITTER chooses, which is no longer simply sys.executable:
# it must be one that can actually import shantytown (aegis-0v97 — a lead's hooks
# were emitted naming /usr/bin/python3, which cannot, so they were dead). These
# tests are about send/drain DIRECTIONS; the interpreter property itself is
# covered by tests/test_hook_interpreter.py.
from shantytown.runtime import _hook_interpreter
_PY = _hook_interpreter()


def test_worker_settings_send_then_haul():
    """send FIRST (the event persists whatever happens), then the haul advance
    (the sequenced-worker self-feed; fail-open, so a worker without a queue is
    exactly as before)."""
    cmds = _stop_commands(settings_for_role("worker"))
    assert cmds == [f"{_PY} -m shantytown.stop_event send",
                    f"{_PY} -m shantytown.stop_event haul"]


def test_lead_settings_send_haul_then_drain():
    """A lead persists, continues own work, then drains reports when unblocked."""
    cmds = _stop_commands(settings_for_role("lead"))
    assert cmds == [f"{_PY} -m shantytown.stop_event send",
                    f"{_PY} -m shantytown.stop_event haul",
                    f"{_PY} -m shantytown.stop_event drain"]


def test_administrator_settings_are_ONE_decision():
    """Root: receives only (no `send`), and its stop is decided ONCE.

    This was [stop_event drain, feed_check] — two commands that could each return
    decision:block for the same stop, neither able to see the other's verdict.
    That is what made a documented hibernate policy inert and scraped the same
    panes three times per turn boundary (docs/stop-policy-spec.md). One entry now
    weighs delivery, Rule Zero and hibernate as five ordered ranks.
    """
    cmds = _stop_commands(settings_for_role("administrator"))
    assert cmds == [f"{_PY} -m shantytown.stop_policy"]


def test_hook_interpreter_actually_exists():
    """The emitted hook must be RUNNABLE, not merely well-formed.

    Regression guard for the live-use bug: the command hardcoded the bare name
    `python`, which does not exist on stock Ubuntu (python3 only), so every Stop
    hook died with `/bin/sh: 1: python: not found` and the whole send/drain route
    silently never ran. A settings file whose interpreter is absent is not a
    hook; it is a no-op that reports success.
    """
    for role in ("worker", "lead", "administrator"):
        for cmd in _stop_commands(settings_for_role(role)):
            interp = cmd.split()[0]
            assert os.path.isabs(interp) and os.path.exists(interp), (
                f"{role} hook interpreter {interp!r} does not exist"
            )


def test_every_role_pre_answers_the_project_mcp_prompt():
    """A fresh workspace asks 'N new MCP servers found — enable?', and that picker
    BLOCKS the ready UI: st agent new then reports could-not-tell for a healthy agent
    (observed on harding's first launch — it sat there until a human hit Enter).
    Every role must launch past it, or launching a NEW agent always needs a human."""
    for role in ("worker", "lead", "administrator"):
        assert settings_for_role(role).get("enableAllProjectMcpServers") is True, (
            f"{role} would stall on the project-MCP consent screen"
        )


def _guard_commands(settings: dict) -> list[str]:
    out = []
    for entry in settings["hooks"].get("PreToolUse", []):
        out += [h["command"] for h in entry["hooks"]]
    return out


def test_every_role_gets_the_yupana_policy_guard():
    """First-class means you cannot launch an UNGUARDED agent by forgetting a flag
    (the operator 2026-07-19). Every role wires yupana's pre-edit guard on edit-shaped tools."""
    for role in ("worker", "lead", "administrator"):
        cmds = _guard_commands(settings_for_role(role))
        assert cmds, f"{role} has no yupana guard — an unguarded agent is launchable"
        assert "yupana hook pre-edit" in cmds[0]
        matcher = settings_for_role(role)["hooks"]["PreToolUse"][0]["matcher"]
        for tool in ("Edit", "Write"):
            assert tool in matcher, f"{role} guard does not cover {tool}"


def test_the_guard_invokes_yupanas_pre_edit_event():
    """The guard must still CALL yupana — laundering the exit code must not become
    "stop asking yupana". It wraps the call; it does not replace it.

    THE BINARY NAME IS PART OF THIS ASSERTION, and that is the point. An earlier
    version of this test asserted the former executable name, which stayed green
    for nine days after the v0.6.0 rename — because the
    test checks what shantytown EMITS, and shantytown emitted the dead name
    faithfully. A guard invoking a binary that is not on PATH exits 127, the
    wrapper's `|| exit 0` swallows it, and empty stdout is ALLOW. So the fleet
    ran unguarded while this test reported the guard as wired. The name is now
    asserted against the live binary deliberately; if the crate is ever renamed
    again, this test is the thing that must go red.

    Separately, the previous version asserted the command VERBATIM, reasoning
    that a `||` wrapper was redundant because "the guard never exits 2". That was
    falsified in production on 2026-07-19: the installed binary knew only
    `post-edit`, clap treated `pre-edit` as a usage error, and clap exits 2 —
    blocking every Write/Edit for every worker. The wrapper is mandatory, and the
    stdout hazard it was accused of is handled by only echoing output on exit 0
    (see _YUPANA_GUARD).
    """
    hook = settings_for_role("worker")["hooks"]["PreToolUse"][0]["hooks"][0]
    assert "yupana hook pre-edit" in hook["command"], "guard no longer consults yupana"
    # Bound to the CONSTANT, not a literal. A literal here is how the ladder
    # drifted: this asserted 5 while yupana's own per-call ceiling was 10, so the
    # test was pinning a parent that not even ONE query could fit, and pinning it
    # is what made the incoherence look intentional.
    assert hook.get("timeout") == runtime.PRE_EDIT_PARENT_TIMEOUT_SECS, (
        "guard has no timeout; a hung guard stalls every edit")
    assert (runtime.PRE_EDIT_PER_CALL_SECS
            < runtime.PRE_EDIT_TOTAL_BUDGET_SECS
            < hook["timeout"]), "per-call < total < parent"


def test_guard_can_never_produce_the_blocking_exit_code(tmp_path):
    """THE fail-open invariant, stated correctly and PROVEN by running it.

    Exit 2 is the ONLY code that blocks a tool call. So the requirement is not
    "always exits 0" — a missing yupana exits 127, which is fine — it is "can never
    exit 2". A guard that could exit 2 would brick every crew agent the moment
    yupana was absent, crashed, or lagging a release.
    """
    import subprocess
    cmd = _guard_commands(settings_for_role("worker"))[0]
    empty = tmp_path / "emptybin"
    empty.mkdir()
    r = subprocess.run(cmd, shell=True, capture_output=True, text=True,
                       env={"PATH": str(empty)})
    assert r.returncode != 2, f"guard hard-blocked with yupana absent (rc={r.returncode})"
    # ALLOW IS SILENCE: it must not forge a permission decision either way.
    assert "permissionDecision" not in r.stdout, "guard forged a decision with no yupana"


def test_guard_cannot_block_when_yupana_is_present_but_stale(tmp_path):
    """THE REGRESSION. The binary ABSENT (127) was already covered; the binary
    PRESENT and older than the event name was not — and that is the case that
    took the fleet down on 2026-07-19. A CLI that does not know the subcommand
    exits 2 (clap's usage-error code), which is the one code Claude Code treats
    as a hard block.

    Specimen: `hook pre-edit` against the pre-rename 0.1.0 binary ->
        error: invalid value 'pre-edit' for '<EVENT>'   (exit 2)
    """
    import subprocess
    cmd = _guard_commands(settings_for_role("worker"))[0]
    stale = tmp_path / "stalebin"
    stale.mkdir()
    fake = stale / "yupana"
    fake.write_text(
        "#!/bin/sh\n"
        "echo \"error: invalid value 'pre-edit' for '<EVENT>'\" >&2\n"
        "exit 2\n"
    )
    fake.chmod(0o755)
    r = subprocess.run(cmd, shell=True, capture_output=True, text=True,
                       env={"PATH": str(stale)})
    assert r.returncode != 2, (
        f"guard passed a stale yupana's usage-error exit 2 straight through (rc={r.returncode}) "
        "— this is the fleet-wide edit outage"
    )
    assert "permissionDecision" not in r.stdout, "guard forged a decision from a failed yupana"


def test_settings_env_carries_BOBBIN_ROLE_for_the_guard_tenant():
    """yupana's shipped spec puts BOBBIN_ROLE in the settings `env` block, and that
    is where the guard reads its tenant. A launch-string export sets it for the
    agent PROCESS, but a hook is re-exec'd by the harness — so settings.env is the
    binding that actually reaches the guard. Without it the guard resolves no
    scope and decides nothing: running, wired, and inert."""
    for role in ("worker", "lead", "administrator"):
        env = settings_for_role(role).get("env", {})
        assert env.get("BOBBIN_ROLE") == role, (
            f"{role} settings carry no tenant; its guard would decide nothing"
        )


def test_unknown_role_is_refused():
    with pytest.raises(ValueError):
        settings_for_role("overlord")


# --- role set EMITS the file (generative, same write as the card) ---------------

def _world(tmp_path: Path) -> Path:
    root = tmp_path / ".shanty"
    (root / "crew").mkdir(parents=True)
    (root / "crew" / "ellie.json").write_text(json.dumps({"role": "worker", "pane": "%1"}))
    return root


def test_role_set_emits_the_settings_file(tmp_path):
    root = _world(tmp_path)
    rc = main(["--root", str(root), "roles", "set", "ellie", "worker"])
    assert rc == OK
    p = root / "settings" / "worker.settings.json"
    assert p.is_file(), "role set did not emit the role's settings.json"
    assert _stop_commands(json.loads(p.read_text())) == [
        f"{_PY} -m shantytown.stop_event send --root {root.resolve()}",
        f"{_PY} -m shantytown.stop_event haul --root {root.resolve()}",
    ]


def test_emitted_hook_carries_an_absolute_root(tmp_path):
    """The hook must reach THIS store, not cwd/.shanty.

    stop_event resolves root as --root, else $SHANTY_ROOT, else CWD/.shanty — and
    the launcher runs the agent in its OWN workspace, which has no .shanty. So an
    unrooted hook looked for the registry under e.g.
    ~/gt/beads_aegis/crew/<agent>/.shanty, found nothing, and every stop event died
    unpersisted: four live workers produced zero events and `events/` was never
    created. Without an absolute root, send/drain silently route nowhere.
    """
    root = _world(tmp_path)
    assert main(["--root", str(root), "roles", "set", "ellie", "worker"]) == OK
    cmd = _stop_commands(json.loads((root / "settings" / "worker.settings.json").read_text()))[0]
    assert "--root " in cmd, "hook has no --root; it will resolve against the agent's cwd"
    given = cmd.split("--root ", 1)[1].strip()
    assert Path(given).is_absolute(), f"hook root {given!r} is not absolute"
    assert Path(given) == root.resolve()


def test_role_set_dry_run_emits_nothing(tmp_path):
    root = _world(tmp_path)
    rc = main(["--root", str(root), "roles", "set", "ellie", "worker", "-n"])
    assert rc == OK
    assert not (root / "settings").exists(), "dry-run emitted a settings file"


# --- THE LOOP CLOSES: role set then st agent new no longer refuses on settings ---------

def test_role_set_then_new_no_longer_refuses_for_missing_settings(tmp_path, monkeypatch):
    """Before #6, st agent new REFUSED a worker with no settings file (the invariant).
    After role set emits it, compose materializes and st agent new proceeds to launch +
    verify. We only assert it got PAST the settings refusal — the pane shows the
    ready banner so verify returns 0."""
    root = _world(tmp_path)
    from shantytown.inbox import FilesInbox
    monkeypatch.setattr(cli, "_inbox", lambda *a, **kw: FilesInbox(root / "inbox"))
    assert main(["--root", str(root), "roles", "set", "ellie", "worker"]) == OK
    # st agent new: a live pane with the ready banner -> verify 0. If settings were still
    # missing, compose would REFUSE (exit 1) before ever creating a session.
    panes = NullPanes(screen="… Welcome to Claude Code …\n? for shortcuts", live=set())
    monkeypatch.setattr(cli, "Tmux", lambda *_a, **_k: panes)
    monkeypatch.setattr(cli, "_LIVE_ATTEMPTS", 1)
    monkeypatch.setattr(cli, "_LIVE_DELAY", 0)
    rc = main(["--root", str(root), "new", "ellie"])
    assert rc == OK, "role set emitted settings but st agent new still refused"
    assert panes.sent, "st agent new should have launched now that settings exist"
    launch = next(text for _, text in panes.sent if "--settings" in text)
    assert "--settings" in launch and "worker.settings.json" in launch


# --- the untracked-work nudge is NOT here, and that is deliberate -------------

def test_settings_does_not_carry_the_untracked_nudge():
    """It lives in the PROVISION consent settings (tests/test_untracked_wiring.py),
    because --settings is emitted only on `role set` and a hook wired there never
    reaches a running fleet (aegis-rcyd). Pinned as an ABSENCE so nobody "fixes"
    the gap by adding it back here: Claude Code merges hooks from every settings
    source, so a second home fires it twice per tool call — double strikes, and
    an escalation at half the threshold.
    """
    for role in ("worker", "lead", "administrator"):
        cmds = [h["command"]
                for entry in settings_for_role(role)["hooks"].get("PreToolUse", [])
                for h in entry.get("hooks", [])]
        assert not [c for c in cmds if "shantytown.untracked" in c], (
            f"{role}'s --settings carries the untracked hook as well as the "
            f"provision consent file; it will fire twice per tool call")


def test_every_role_gets_the_yupana_work_item_briefing():
    """The CONTEXT consumer of yupana's scope ladder must actually reach agents.

    It was built, ablation-evaluated at macro-F1 0.954, and wired to NOBODY:
    SessionStart emitted only the static query-first directive, so the briefing
    ran zero times in the fleet. A control that is fully built and never invoked
    is the failure class yupana's own docs put third in their incident list, and
    it is invisible precisely because nothing errors — the briefing simply never
    appears.

    Asserted per role, because "first-class" means you cannot launch an
    unbriefed agent by forgetting a flag.
    """
    for role in ("worker", "lead", "administrator"):
        cmds = [h["command"]
                for group in settings_for_role(role)["hooks"]["SessionStart"]
                for h in group["hooks"]]
        assert any("yupana hook session-start" in c for c in cmds), \
            f"{role} gets no work-item briefing: {cmds}"


def test_the_briefing_does_not_displace_the_query_first_directive():
    """The control for the test above. The two are COMPLEMENTARY — query_first
    tells an agent to ask the graph, the briefing hands over what the graph
    already knows about the item on its hook — so an assertion that only checks
    for the briefing would pass against a change that dropped the directive."""
    cmds = [h["command"]
            for group in settings_for_role("worker")["hooks"]["SessionStart"]
            for h in group["hooks"]]
    assert any("shantytown.query_first" in c for c in cmds), \
        f"query_first was displaced rather than joined: {cmds}"


def test_bash_calls_are_traced_even_with_no_deployment_guard():
    """yupana's action trace must be emitted unconditionally.

    The promotion ladder from advise to enforce is gated on REPLAY over recorded
    actions — "would this rule have blocked anything that actually happened" —
    and the hook was wired nowhere, so there were no records. The roadmap was
    stalled on missing data, not missing code.

    The trace gets its OWN matcher group rather than riding the deployment's
    Bash guard, because that guard is emitted only when SHANTY_BASH_GUARD is
    configured. A deployment with no host guard still needs its actions
    attributable. This test runs with no guard configured, which is the case
    that would silently lose the trace.
    """
    cmds = [h["command"]
            for group in settings_for_role("worker")["hooks"]["PreToolUse"]
            if group.get("matcher") == "Bash"
            for h in group["hooks"]]
    assert any("yupana hook pre-bash" in c for c in cmds), \
        f"Bash calls are not traced: {cmds}"


def test_the_trace_can_never_block_a_bash_call():
    """RECORD-ONLY is not a claim to make in a docstring alone. Exit 2 is Claude
    Code's only blocking channel; the trace command must never reach it, however
    yupana exits — including 127 when the binary is absent, which is the case
    that made the edit guard's own rename go unnoticed."""
    import subprocess
    cmd = [h["command"]
           for group in settings_for_role("worker")["hooks"]["PreToolUse"]
           if group.get("matcher") == "Bash"
           for h in group["hooks"]
           if "pre-bash" in h["command"]][0]
    r = subprocess.run(cmd, shell=True, input="{}", capture_output=True,
                       text=True, env={"PATH": "/nonexistent"})
    assert r.returncode != 2, f"the trace hard-blocked Bash (rc={r.returncode})"
