"""The harness split — WHICH agent program a card runs (shantytown/harness.py).

Claude Code was hardcoded in two places that had to agree and had no way to: the
argv in ClaudeRuntime.compose, and the settings.json FORMAT in settings_for_role.
A Harness owns both. Claude is the only implementation, so the ONE thing these
tests have to prove is that the refactor changed NOTHING:

  test_compose_is_byte_identical_for_every_existing_card_shape pins the composed
  string against literals CAPTURED FROM THE PRE-REFACTOR CODE (git HEAD before
  the change, run over the same six cards). Not "looks right" — the same bytes.

The other half is the field: a card can now SAY which harness, files.py must
round-trip it like workspace/model, and a name we do not implement must REFUSE
rather than fall back to claude. A card that asks for opencode and silently gets
claude is a launch that succeeded at being the wrong thing.

THE SECOND HARNESS (codex) has its own file — tests/test_codex_harness.py. What
stays here is the CLAUDE side and the SEAM, and the refactor test above is what
those are for: widening the interface for codex must not move one byte of what
nine live agents launch with.
"""
from __future__ import annotations
import json
from pathlib import Path

import pytest

from shantytown import harness as harness_mod
from shantytown.files import FilesRegistry
from shantytown.protocols import Agent
from shantytown.runtime import (ClaudeRuntime, CapabilityError, HookSpec,
                                require_capability, settings_for_role)
from shantytown.tmux import NullPanes


class _NonBlockingHarness:
    """A REGISTERED harness that cannot deliver blocking stop hooks — the harness-
    level twin of StoplessRuntime, so the capability gate can be shown to CLOSE (and,
    for a worker, OPEN) through the object the CARD actually selects. Kept test-only
    and injected: what is under test here is the GATE, and it must be shown to
    close on the CAPABILITY rather than on any program's name — both programs
    this build ships declare blocking_stop, so without a double there would be
    nothing left to refuse and the closing half would stop being exercised."""
    name = "stopless-test"

    def launch(self, card, settings_path, root=None):
        return f"SHANTY_AGENT={card.name} stopless-test --settings {settings_path}"

    def settings(self, role, root=None):
        return {}

    def carries_settings(self, launch, settings_path):
        return "--settings" in launch

    def hooks(self, card):
        return HookSpec(blocking_stop=False)


# Captured from the implementation as it stood BEFORE harness.py existed, by
# running the old ClaudeRuntime.compose over these cards. If a flag, an env var,
# or the order of any of it changes, this fails — which is the entire point of a
# refactor test. (Cards: plain worker; lead with a workspace and dangerous; admin
# with a workspace. Each once with no root, once with a root.)
_CARDS = [
    Agent(name="ellie", role="worker"),
    Agent(name="malcolm", role="lead", workspace="/home/w", dangerous=True),
    Agent(name="arnold", role="administrator", workspace="/x"),
]
# The launch string, pinned BYTE FOR BYTE. It moved once, deliberately, when
# BEADS_ACTOR was added (GitHub #24): every agent's bd events were written as
# $USER — `ubuntu` for the whole fleet — so an assignment that flipped between two
# agents could not say who did it. The card already knew the name; the audit trail
# just never got told.
#
# ST_ROLES was added (GitHub #37): st CARRIES the stacked role set to the agent,
# opaquely. It is emitted for EVERY card, including one whose set is just its tree
# position, so an agent's own view of itself does not depend on whether its card
# has been migrated. ST_ROLE_DOMAIN / ST_REPORTS_TO ride the same way but are
# OMITTED when absent rather than emitted empty — an empty env var reads as a
# declared empty answer, and these cards have neither.
#
# The model carrier deliberately clears inherited SHANTY_MODEL before launching
# cards with no declared selection, so stale parent provenance cannot survive.
# The final command uses exec so isolation cannot leave sh in the foreground.
# Any OTHER change to these strings is drift, which is what the test below is for.
_BEFORE = {
    (None, "ellie"):
        "exec env -u SHANTY_MODEL -u QUIPU_AGENT_CLASS SHANTY_TASK=worker QUIPU_TASK=worker QUIPU_AGENT=ellie SHANTY_AGENT=ellie BOBBIN_ROLE=worker BEADS_ACTOR=ellie SEEDS_ACTOR=ellie ST_ROLES=worker claude "
        "--no-chrome --remote-control ellie --settings /s/worker.json",
    (None, "malcolm"):
        "cd /home/w && exec env -u SHANTY_MODEL -u QUIPU_AGENT_CLASS SHANTY_TASK=lead QUIPU_TASK=lead QUIPU_AGENT=malcolm SHANTY_AGENT=malcolm BOBBIN_ROLE=lead BEADS_ACTOR=malcolm SEEDS_ACTOR=malcolm "
        "ST_ROLES=lead claude --no-chrome --remote-control malcolm "
        "--dangerously-skip-permissions --settings /s/lead.json",
    (None, "arnold"):
        "cd /x && exec env -u SHANTY_MODEL -u QUIPU_AGENT_CLASS SHANTY_TASK=administrator QUIPU_TASK=administrator QUIPU_AGENT=arnold SHANTY_AGENT=arnold BOBBIN_ROLE=administrator "
        "BEADS_ACTOR=arnold SEEDS_ACTOR=arnold ST_ROLES=administrator claude --no-chrome --remote-control arnold "
        "--settings /s/administrator.json",
    ("/store/r", "ellie"):
        "exec env -u SHANTY_MODEL -u QUIPU_AGENT_CLASS SHANTY_TASK=worker QUIPU_TASK=worker QUIPU_AGENT=ellie SHANTY_ROOT=/store/r SHANTY_AGENT=ellie BOBBIN_ROLE=worker "
        "BEADS_ACTOR=ellie SEEDS_ACTOR=ellie ST_ROLES=worker claude --no-chrome --remote-control ellie "
        "--settings /s/worker.json",
    ("/store/r", "malcolm"):
        "cd /home/w && exec env -u SHANTY_MODEL -u QUIPU_AGENT_CLASS SHANTY_TASK=lead QUIPU_TASK=lead QUIPU_AGENT=malcolm SHANTY_ROOT=/store/r SHANTY_AGENT=malcolm BOBBIN_ROLE=lead "
        "BEADS_ACTOR=malcolm SEEDS_ACTOR=malcolm ST_ROLES=lead claude --no-chrome --remote-control malcolm "
        "--dangerously-skip-permissions --settings /s/lead.json",
    ("/store/r", "arnold"):
        "cd /x && exec env -u SHANTY_MODEL -u QUIPU_AGENT_CLASS SHANTY_TASK=administrator QUIPU_TASK=administrator QUIPU_AGENT=arnold SHANTY_ROOT=/store/r SHANTY_AGENT=arnold "
        "BOBBIN_ROLE=administrator BEADS_ACTOR=arnold SEEDS_ACTOR=arnold ST_ROLES=administrator claude --no-chrome "
        "--remote-control arnold --settings /s/administrator.json",
}


def _runtime(root=None):
    return ClaudeRuntime(NullPanes(), lambda c: f"/s/{c.role}.json", root=root)


@pytest.mark.parametrize("root", [None, "/store/r"])
@pytest.mark.parametrize("card", _CARDS, ids=[c.name for c in _CARDS])
def test_compose_is_byte_identical_for_every_existing_card_shape(card, root):
    """THE REFACTOR TEST. Every existing card composes the same bytes it did
    before the harness split. Nine agents are running on this host; a launcher
    that quietly dropped --no-chrome or reordered the env would be discovered the
    next time one of them was restarted, by hand, at the worst moment."""
    expected = _BEFORE[(root, card.name)].replace(
        " claude ", " CLAUDE_CODE_DISABLE_AUTO_MEMORY=1 claude ", 1)
    assert _runtime(root).compose(card) == expected


def test_a_card_with_no_harness_field_is_claude():
    """Every card in existence today. The default is not a fallback for an
    unrecognised value — it is the answer for an UNSET one."""
    assert harness_mod.name_for(Agent(name="ellie")) == "claude"
    assert harness_mod.for_card(Agent(name="ellie")).name == "claude"
    assert harness_mod.get(None).name == "claude"


def test_the_settings_format_is_the_harness_s_and_is_unchanged():
    """settings_for_role now DISPATCHES to the harness. Same file, same bytes:
    the emitted settings are what nine live agents' hooks are wired from."""
    from shantytown.runtime import claude_settings_for_role
    for role in ("worker", "lead", "administrator"):
        via_harness = harness_mod.get("claude").settings(role, root="/store/r")
        assert settings_for_role(role, root="/store/r") == via_harness
        assert via_harness == claude_settings_for_role(role, root="/store/r")
        # and it is still Claude Code's schema, not a generic one
        assert "Stop" in via_harness["hooks"]


def test_every_role_gets_the_query_first_session_start_hook():
    """aegis-rcyd adoption fix: QUERY-FIRST is injected at SessionStart for EVERY
    role (not role-scoped), via the query_first module — the same live-context
    injection the bobbin-first hint uses, because a CLAUDE.md line alone did not
    move quipu-query adoption."""
    from shantytown.runtime import claude_settings_for_role
    for role in ("worker", "lead", "administrator"):
        hooks = claude_settings_for_role(role, root="/store/r")["hooks"]
        assert "SessionStart" in hooks, f"{role} has no SessionStart hook"
        cmds = [h["command"] for grp in hooks["SessionStart"] for h in grp["hooks"]]
        assert any("shantytown.query_first" in c for c in cmds), \
            f"{role} SessionStart does not inject query_first: {cmds}"


def test_query_first_directive_is_actionable_and_host_agnostic():
    """The hook's stdout is what lands in context, so it must NAME the rule, give
    a runnable one-liner, and hardcode no internal host (it uses the agent's own
    $QUIPU_SERVER)."""
    from shantytown import query_first
    d = query_first.DIRECTIVE
    assert "QUERY-FIRST" in d
    assert "quipu_search" in d, "does not name the provisioned MCP tool"
    assert "$QUIPU_SERVER" in d and "/search" in d, "no runnable REST fallback"
    assert "grep-first" in d, "does not name the behavior it displaces"
    assert ".lan" not in d and ".svc" not in d, "leaks an internal host"
    assert query_first.main() == 0


def test_an_unimplemented_harness_is_refused_not_defaulted(tmp_path):
    """A card naming a harness we do not ship must NOT launch claude. Silently
    substituting a different program is the failure this whole file exists to
    prevent — and it would report success.

    The name moves whenever its former subject becomes implemented: a refusal
    test whose subject we have since implemented stops testing the refusal."""
    card = Agent(name="ellie", role="worker", harness="not-implemented")
    with pytest.raises(harness_mod.UnknownHarness):
        _runtime().compose(card)


# --- the capability declaration lives on the harness now (aegis-85ox) ------------

def test_claude_harness_declares_the_blocking_stop_capability():
    """The declaration MOVED here, onto the program the card selects. Claude Code
    delivers blocking stop hooks, so a lead/administrator on it is hostable — and
    the gate, asked the harness directly, opens for it."""
    h = harness_mod.ClaudeHarness()
    assert h.hooks(Agent(name="x", role="lead")).blocking_stop is True
    require_capability(h, Agent(name="x", role="administrator"))    # must not raise


def test_claude_runtime_hooks_FORWARD_to_the_cards_harness():
    """ClaudeRuntime no longer declares blocking_stop itself — it forwards to the
    card's harness, so there is ONE source of truth and the two cannot drift (the
    drift that let the gate rubber-stamp a non-claude card). A card naming a
    non-blocking harness makes the RUNTIME report non-blocking too."""
    rt = _runtime()
    assert rt.hooks(Agent(name="x", role="lead")).blocking_stop is True   # claude
    # forwards to whatever the card names:
    import pytest as _pytest
    with _pytest.MonkeyPatch.context() as m:
        m.setitem(harness_mod._HARNESSES, "stopless-test", _NonBlockingHarness())
        card = Agent(name="x", role="lead", harness="stopless-test")
        assert rt.hooks(card).blocking_stop is False


@pytest.mark.parametrize("role,hostable", [("worker", True), ("lead", False),
                                           ("administrator", False)])
def test_the_gate_asks_the_CARDS_harness_not_the_runtime(monkeypatch, role, hostable):
    """THE FIX. Build a ClaudeRuntime (blocking_stop=True) — exactly what the CLI
    always builds — but give the card a NON-blocking harness. Before aegis-85ox the
    gate asked `self` and rubber-stamped the lead; now it asks the program the card
    NAMES and refuses. The worker is the positive control: the gate must still OPEN
    for a role that needs no stop delivery, and the launch must carry the CARD's
    program, proving compose went through card.harness rather than claude's argv."""
    monkeypatch.setitem(harness_mod._HARNESSES, "stopless-test", _NonBlockingHarness())
    card = Agent(name="malcolm", role=role, harness="stopless-test")
    rt = _runtime()
    if hostable:
        assert "stopless-test --settings" in rt.compose(card)         # gate OPENS
    else:
        with pytest.raises(CapabilityError, match="blocking stop hooks"):
            rt.compose(card)                                       # gate CLOSES


def test_the_card_round_trips_the_harness_field(tmp_path: Path):
    """files.py must read and preserve `harness` exactly like workspace/model —
    including across a `role set`, which does not own the field."""
    crew = tmp_path / "crew"
    crew.mkdir()
    (crew / "ellie.json").write_text(json.dumps(
        {"role": "worker", "harness": "claude", "workspace": "/w"}))
    reg = FilesRegistry(crew)
    assert reg.get("ellie").harness == "claude"

    # A role change must not wipe it (the model/#9 bug, one field over).
    reg.set(Agent(name="ellie", role="lead"))
    assert reg.get("ellie").harness == "claude"
    assert json.loads((crew / "ellie.json").read_text())["harness"] == "claude"


def test_a_card_without_the_field_stays_without_it(tmp_path: Path):
    """The default is not written into every card on the next `role set`. A
    persisted "claude" would be a claim the card never made, and the fleet's
    cards are read by humans."""
    crew = tmp_path / "crew"
    crew.mkdir()
    (crew / "ian.json").write_text(json.dumps({"role": "worker"}))
    reg = FilesRegistry(crew)
    reg.set(Agent(name="ian", role="worker"))
    assert "harness" not in json.loads((crew / "ian.json").read_text())
    assert harness_mod.name_for(reg.get("ian")) == "claude"
