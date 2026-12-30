"""Sanitized Codex 0.161 SGR observations; never send keys or retain bodies."""
import json
import subprocess
from types import SimpleNamespace

import pytest

from shantytown import input_box, input_observation as observation, tmux, triage
from test_codex_0161_composer import PROMPT, frame


@pytest.mark.parametrize("body,state,reason", [
    ("fixture notice\n" * 10, triage.INPUT_QUEUED, "typed-composer"),
    ("\x1b[2mghost fixture\x1b[0m", triage.INPUT_PLACEHOLDER, "ghost-composer"),
    ("", triage.INPUT_EMPTY, "empty-composer"),
])
def test_actual_framed_states_are_not_changed(body, state, reason):
    screen = frame(body)
    calls = []
    panes = SimpleNamespace(capture=lambda *a, **kw: calls.append(kw) or screen)
    result = observation.capture(panes, "fixture", wall_clock=lambda: 1000,
                                 monotonic=lambda: 2)
    assert (result["state"], result["reason"]) == (state, reason)
    assert result["state"] == triage.input_state(screen)
    assert result["observed_at"] == 1000
    assert calls == [{"attrs": True, "timeout": 5, "check": True}]
    assert "fixture" not in json.dumps(result)


def test_unknown_and_busy_are_separate_and_text_free():
    for screen in ("› private fixture", "ordinary private output",
                   triage.strip_attrs(frame("private fixture\n" * 10))):
        result = observation.classify(screen, started_at=1, observed_at=2, elapsed_seconds=1)
        assert result["state"] in (triage.INPUT_UNKNOWN, triage.INPUT_ABSENT)
        assert "private" not in json.dumps(result)
    screen = "• Working (12s • esc to interrupt)\n" + frame("fixture queue")
    result = observation.classify(screen, started_at=1, observed_at=2, elapsed_seconds=1)
    assert result["busy"] is True
    assert result["state"] == triage.INPUT_QUEUED


@pytest.mark.parametrize("failure,reason", [
    (subprocess.TimeoutExpired("private command", 5), "capture-timeout"),
    (OSError("private failure"), "capture-failed"),
    (subprocess.CalledProcessError(1, "private command"), "capture-failed"),
])
def test_capture_failures_retain_bounded_why_not_exception_text(failure, reason):
    def fail(*a, **kw):
        raise failure
    result = observation.capture(SimpleNamespace(capture=fail), "fixture")
    assert result["state"] == triage.INPUT_UNKNOWN
    assert result["reason"] == reason
    assert result["busy"] is None
    assert "private" not in json.dumps(result)
    assert result["observed_at"] >= result["started_at"]


@pytest.mark.parametrize("screen,reason", [(None, "invalid-capture"),
                                           ("x" * 131073, "capture-limit")])
def test_incomplete_capture_is_not_empty(screen, reason):
    result = observation.capture(SimpleNamespace(capture=lambda *a, **kw: screen), "fixture")
    assert result["state"] == triage.INPUT_UNKNOWN
    assert result["reason"] == reason


@pytest.mark.parametrize("returncode,screen,state,reason,busy", [
    (0, "", triage.INPUT_ABSENT, "no-composer-frame", False),
    (0, "ordinary output", triage.INPUT_ABSENT, "no-composer-frame", False),
    (1, "", triage.INPUT_UNKNOWN, "capture-failed", None),
    (1, frame("private stale input"), triage.INPUT_UNKNOWN, "capture-failed", None),
])
def test_native_adapter_preserves_capture_outcome(monkeypatch, returncode, screen,
                                                 state, reason, busy):
    calls = []

    def run(cmd, **kwargs):
        calls.append((cmd, kwargs))
        return subprocess.CompletedProcess(cmd, returncode, stdout=screen,
                                           stderr="private adapter detail")

    monkeypatch.setattr(tmux.subprocess, "run", run)
    result = observation.capture(tmux.Tmux(socket="offline-fixture"), "offline-pane")
    assert (result["state"], result["reason"], result["busy"]) == (state, reason, busy)
    assert len(calls) == 1
    cmd, kwargs = calls[0]
    assert "capture-pane" in cmd and "-e" in cmd
    assert "send-keys" not in cmd
    assert kwargs == {"capture_output": True, "text": True, "timeout": 5}
    assert "private" not in json.dumps(result) and "offline-pane" not in json.dumps(result)


def test_native_timeout_and_default_capture_contract(monkeypatch):
    panes = tmux.Tmux(socket="offline-fixture")
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(tmux.subprocess, "run", lambda cmd, **kw:
                      subprocess.CompletedProcess(cmd, 1, stdout="", stderr="private"))
        assert panes.capture("offline-pane") == ""
        with pytest.raises(subprocess.CalledProcessError):
            panes.capture("offline-pane", check=True)

    def timeout(*args, **kwargs):
        raise subprocess.TimeoutExpired("private adapter detail", 5)

    monkeypatch.setattr(tmux.subprocess, "run", timeout)
    result = observation.capture(panes, "offline-pane")
    assert (result["state"], result["reason"], result["busy"]) == (
        triage.INPUT_UNKNOWN, "capture-timeout", None)
    assert "private" not in json.dumps(result)


def test_offline_panes_support_checked_capture():
    result = observation.capture(tmux.NullPanes(screen="ordinary output"), "offline-pane")
    assert (result["state"], result["reason"]) == (triage.INPUT_ABSENT, "no-composer-frame")


RULE = "\x1b[38;5;244m" + "─" * 80 + "\x1b[0m"
GHOST = "\x1b[2mprivate suggestion\x1b[0m"


def history_screen(previous, body=GHOST):
    return "\n".join([
        previous, *(["output"] * 17), RULE, PROMPT + body, RULE,
        "\x1b[2mGPT-6 · ~/private\x1b[0m", "⚠ 3 warnings · f2 to view", "status",
    ])


@pytest.mark.parametrize("screen,state,reason,verdict,detail", [
    (history_screen(PROMPT + "private history"), triage.INPUT_UNKNOWN,
     "ambiguous-codex-prompts", input_box.UNKNOWN, "Ambiguous Codex prompts"),
    ("output\n" * 90 + history_screen(""), triage.INPUT_UNKNOWN,
     "ambiguous-codex-prompts", input_box.UNKNOWN, "Ambiguous Codex prompts"),
    ("\x1b[2moutput\x1b[0m\n" * 90 + triage.strip_attrs(history_screen("")),
     triage.INPUT_UNKNOWN, "ambiguous-codex-prompts", input_box.UNKNOWN,
     "Ambiguous Codex prompts"),
    (PROMPT + "private draft\nGPT-6\n? for shortcuts\n" + frame(GHOST),
     triage.INPUT_UNKNOWN, "ambiguous-codex-prompts", input_box.UNKNOWN,
     "Ambiguous Codex prompts"),
    (triage.strip_attrs(history_screen("")), triage.INPUT_UNKNOWN,
     "stripped-attributes", input_box.UNKNOWN, "styling is missing"),
    (triage.strip_attrs(history_screen("")).replace("output", "\x1b[2moutput\x1b[0m", 1),
     triage.INPUT_UNKNOWN, "stripped-attributes", input_box.UNKNOWN, "styling is missing"),
    (">_ OpenAI Codex\noutput\n› private draft\nGPT-6 · ~/project",
     triage.INPUT_UNKNOWN, "stripped-attributes", input_box.UNKNOWN, "styling is missing"),
    (">_ OpenAI Codex\n\x1b[2moutput\x1b[0m\n› private draft\nGPT-6 · ~/project",
     triage.INPUT_UNKNOWN, "stripped-attributes", input_box.UNKNOWN, "styling is missing"),
    ("\x1b[2moutput\x1b[0m\n› private draft\n>_ OpenAI Codex\nGPT-6 · ~/project",
     triage.INPUT_UNKNOWN, "ambiguous-codex-prompts", input_box.UNKNOWN,
     "Ambiguous Codex prompts"),
    ("\x1b[2moutput\x1b[0m\n❯ private", triage.INPUT_UNKNOWN,
     "stripped-attributes", input_box.UNKNOWN, "styling is missing"),
    ("private output", triage.INPUT_ABSENT, "no-composer-frame", input_box.ABSENT,
     "No composer frame"),
    (history_screen("\x1b[1;2m› private history\x1b[0m"), triage.INPUT_PLACEHOLDER,
     "ghost-composer", input_box.GHOST, ""),
    (history_screen(""), triage.INPUT_PLACEHOLDER, "ghost-composer", input_box.GHOST, ""),
    (history_screen("", "private draft"), triage.INPUT_QUEUED,
     "typed-composer", input_box.TYPED, ""),
    (frame("private wrapped\n" * 10), triage.INPUT_QUEUED,
     "typed-composer", input_box.TYPED, ""),
], ids=["conflict", "clipped", "clipped-plain", "forged-footer", "stripped",
        "stripped-with-styled-output", "banner", "banner-with-styled-output",
        "banner-after-prompt", "plain-prompt",
        "absent", "dim-history", "no-history", "typed", "wrapped"])
def test_diagnostics_explain_one_capture(screen, state, reason, verdict, detail):
    assert_diagnostics(screen, state, reason, verdict, detail)


@pytest.mark.parametrize("output", ["output", "\x1b[2moutput\x1b[0m"])
@pytest.mark.parametrize("warning", ["", "\n⚠ 1 warning · f2 to view"])
def test_footerless_prompt_missing_style(output, warning):
    rule = "─" * 80
    screen = f"{output}\n{rule}\n› private draft\n{rule}{warning}"
    assert_diagnostics(screen, triage.INPUT_UNKNOWN, "stripped-attributes",
                       input_box.UNKNOWN, "styling is missing")


@pytest.mark.parametrize("prefix", ["", "› private history\n" + RULE + "\n"])
def test_footerless_missing_upper_rule_or_conflicting_prompt(prefix):
    screen = f"\x1b[2moutput\x1b[0m\n{prefix}› private draft\n{RULE}"
    assert_diagnostics(screen, triage.INPUT_UNKNOWN, "ambiguous-codex-prompts",
                       input_box.UNKNOWN, "Ambiguous Codex prompts")


def assert_diagnostics(screen, state, reason, verdict, detail):
    captures = iter([screen, screen])
    panes = SimpleNamespace(capture=lambda pane, *, attrs, **kw: next(captures) if attrs else "")
    shown = input_box.show(panes, "offline")
    result = observation.capture(panes, "offline")
    assert (result["state"], result["reason"]) == (state, reason)
    assert shown.verdict == verdict
    assert detail in shown.detail
    assert "private" not in shown.detail + json.dumps(result)
    if state == triage.INPUT_UNKNOWN:
        assert triage.input_state(screen, for_submission=True) == triage.INPUT_UNKNOWN
