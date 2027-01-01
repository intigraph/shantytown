"""Synthetic first-run panes only. No provider process or real workspace."""
from dataclasses import replace
from types import SimpleNamespace

import pytest

from shantytown import cli, ephemeral
from shantytown.protocols import Agent
from shantytown.runtime import ClaudeRuntime


WORKSPACE = "/work/long-path/checkout"
NO = """ Accessing workspace:
 /work/long-pa
 th/checkout

 Do you trust the contents of this project?
 Antigravity CLI requires permission to read, edit, and execute files here.

   Yes, I trust this folder
 > No, exit
 ↑/↓ Navigate · enter Confirm
 Gemini Neon · high
"""
YES = NO.replace("  Yes", "> Yes").replace("> No", "  No")


class Pane:
    def __init__(self, initial=NO, moved=YES, submitted="ready"):
        self.screen = initial
        self.moved = moved
        self.submitted = submitted
        self.keys = []

    def capture(self, session):
        return self.screen

    def select_next(self, session):
        self.keys.append("Down")
        self.screen = self.moved

    def submit(self, session):
        self.keys.append("Enter")
        self.screen = self.submitted


@pytest.fixture
def observe(monkeypatch):
    monkeypatch.setattr(cli, "_LIVE_DELAY", 0)
    monkeypatch.setattr(cli, "_LIVE_ATTEMPTS", 4)
    runtime = ClaudeRuntime.__new__(ClaudeRuntime)
    runtime.is_live = lambda screen: screen == "ready"
    card = Agent(name="eph-task-abcdef", role="worker", harness="agy",
                 workspace=WORKSPACE, chrome=True)

    def run(pane, guard=lambda: "", workspace=WORKSPACE):
        elected = replace(card, workspace=workspace)
        return cli._observe_live(runtime, pane, "job", elected, trust_guard=guard)
    return run


def test_wrapped_path_guarded_navigation_then_separate_readiness(observe):
    pane = Pane()
    checks = []
    assert observe(pane, lambda: checks.append(list(pane.keys)) or "")
    assert checks == [[], ["Down"]]
    assert pane.keys == ["Down", "Enter"]


def test_preselected_requires_fresh_confirmation_and_does_not_prove_ready(observe):
    pane = Pane(YES, submitted=YES)
    assert not observe(pane)
    assert pane.keys == ["Enter"]
    pane = Pane(YES)

    def change():
        pane.screen = NO
        return ""

    assert not observe(pane, change)
    assert pane.keys == []


@pytest.mark.parametrize("screen", [
    NO, "", "ready", "Terms of Service", "Data Use",
    YES.replace("\n th/checkout", "\n  th/checkout"),
    YES.replace("\n th/checkout", "\nth/checkout"),
    YES.replace("\n th/checkout", "\n\tth/checkout"),
    YES.replace("long-pa\n", "long-pa \n"),
    YES.replace("long-pa\n", "long-pa\n   \n"),
    YES.replace(" /work", "  /work"),
    YES.replace("checkout\n", "checkout \n"),
    YES.replace("checkout", "checkout-other"),
    YES.replace("checkout", "other/../checkout"),
    YES.replace("folder", "folder and home"),
    YES.replace("No,", "> No,"),
    YES.replace("> Yes", "Yes"),
    YES.replace("> Yes", "❯ Yes"),
    YES.replace("No, exit", "Accept data use"),
    YES + "Terms of Service", "Data Use\n" + YES,
    YES.replace("enter Confirm", "enter Accept"),
    YES.replace("Gemini Neon · high", ""),
    "Trust this repository?\n❯ Yes, I trust this repository",
    "Do you trust the files in this folder?\n1. Yes, I trust this folder",
])
def test_never_submit_on_changed_or_unproven_selection(observe, screen):
    pane = Pane(moved=screen)
    assert not observe(pane)
    assert pane.keys == ["Down"]
    if screen not in (NO, "ready"):
        pane = Pane(initial=screen)
        assert not observe(pane)
        assert not pane.keys


@pytest.mark.parametrize("guard", [None, lambda: None, lambda: "foreign hook"])
def test_no_navigation_without_positive_guard(observe, guard):
    pane = Pane()
    assert not observe(pane, guard)
    assert not pane.keys


def test_guard_revoked_after_move(observe):
    pane = Pane()
    answers = iter(["", "changed hooks"])
    assert not observe(pane, lambda: next(answers))
    assert pane.keys == ["Down"]


def test_guard_cannot_verify_a_different_checkout(monkeypatch, tmp_path, observe):
    monkeypatch.setattr(cli, "_kit_for_guard", lambda root: ((), None, None, None))
    monkeypatch.setattr(ephemeral, "read", lambda *args: {"workspace": "/other"})
    monkeypatch.setattr(ephemeral, "trust_surface_refusal", lambda *args, **kw: "")
    card = Agent(name="eph-task-abcdef", role="worker", harness="agy", workspace=WORKSPACE)
    pane = Pane()
    assert not observe(pane, cli._job_trust_guard(SimpleNamespace(root=tmp_path), card))
    assert not pane.keys


@pytest.mark.parametrize("workspace", [None, "", "work/long-path/checkout", "/work/long-path"])
def test_requires_elected_absolute_workspace(observe, workspace):
    pane = Pane(NO.replace("/work", "work") if workspace and workspace[0] != "/" else NO)
    assert not observe(pane, workspace=workspace)
    assert not pane.keys
