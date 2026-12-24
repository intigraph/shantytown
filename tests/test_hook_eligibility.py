"""The firing check against the events agents really raised.

Events are written by the real capture hook (`stats.capture`), so these tests also fail
if that record stops carrying what eligibility is decided from.
"""
from __future__ import annotations

import io
import json
import sys

import pytest

from shantytown import cli, hook_bundles as hb, hook_eligibility as he, stats
from shantytown.launched import FilesLaunches
from tests.test_hook_bundles import bundle, emit, register

LAUNCH = 1_000_000.0
NOW = LAUNCH + 20_000
CMD = "example-tool capture"
EVIDENCE = "example-tool last-run"
EDIT = "Write|Edit|MultiEdit"


@pytest.fixture
def root(tmp_path):
    (tmp_path / "hook-bundles").mkdir()
    return tmp_path


@pytest.fixture
def raise_event(root, monkeypatch):
    """Deliver one harness event to st's own capture hook at time `at`."""
    calls = iter(range(10_000))

    def deliver(event, at, tool=None, session="s1", agent="alice", call=None, **extra):
        payload = {"hook_event_name": event, "session_id": session, **extra}
        if tool:
            payload |= {"tool_name": tool, "tool_input": {},
                        "tool_use_id": call or f"c{next(calls)}"}
        monkeypatch.setenv("SHANTY_AGENT", agent)
        # A named, readable token file keeps the capture's masking refusal out
        # of these verdicts; that refusal has its own tests.
        token = root / "fixture-token"
        token.write_text("fixture-token-value-not-a-secret\n")
        monkeypatch.setenv("QUIPU_AUTH_TOKEN_FILE", str(token))
        monkeypatch.setattr(stats.time, "time", lambda: at)
        monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(payload)))
        stats.main(["capture", "--root", str(root)])

    def tool(name, at, failed=False, **kw):
        call = f"t{next(calls)}"
        deliver("PreToolUse", at, name, call=call, **kw)
        deliver("PostToolUseFailure" if failed else "PostToolUse", at + 1, name, call=call,
                tool_response={"ok": True}, **kw)
    deliver.tool = tool
    return deliver


def firing(root, event, matcher=None, last=None, why="", now=NOW, launched_at=LAUNCH, agents=("alice",),
           harness="claude"):
    hook = {"event": event, "command": CMD, "harnesses": [harness],
            "evidence": {"command": EVIDENCE, "max_age_seconds": 3600}}
    if matcher:
        hook["matcher"] = matcher
    register(root, bundle(hooks=[hook]))
    path = emit(root, harness, "worker")
    running = [hb.Running(a, str(path), launch_bytes=path.read_bytes(), launched_at=launched_at)
               for a in agents]
    res = hb.check(root)
    hb.apply_live(res, running)
    hb.apply_firing(res, hb.load(root), now=now, runner=lambda _: (last, why), running=running,
                    last_active=stats.last_activity(root),
                    last_stopped=stats.last_activity(root, kind="stop", until=now - he.SKEW_S),
                    log=he.read(root, agents, now))
    [item] = [i for i in res.items if i["event"] == event and i["command"] == CMD]
    return item, res


NO_RECEIPT = hb.EvidenceFailure.of("evidence command exited 1: no receipt", "no-receipt")


# --- SessionEnd -------------------------------------------------------------------

@pytest.mark.parametrize("last,why", [(LAUNCH - 5000, ""), (None, NO_RECEIPT)])
def test_a_live_sessions_future_end_is_not_silent(root, raise_event, last, why):
    raise_event.tool("Bash", NOW - 9000)
    raise_event.tool("Bash", NOW - 100)
    item, res = firing(root, "SessionEnd", last=last, why=why)
    assert (item["firing"], item["eligibility"]) == (hb.NOT_CHECKED, "none")
    assert "no eligible SessionEnd" in item["detail"] and res.exit_code == 0


@pytest.mark.parametrize("last,why", [(LAUNCH - 5000, ""), (None, NO_RECEIPT)])
def test_control_an_ended_session_without_a_receipt_IS_silent(root, raise_event, last, why):
    raise_event.tool("Bash", NOW - 9000, session="s1")
    raise_event.tool("Bash", NOW - 5000, session="s2")
    item, res = firing(root, "SessionEnd", last=last, why=why)
    assert (item["firing"], item["eligibility"]) == ("silent", "observed")
    assert item["opportunity"]["agent"] == "alice" and res.exit_code == 1


def test_a_receipt_for_the_ended_session_covers_it(root, raise_event):
    raise_event.tool("Bash", NOW - 9000, session="s1")
    raise_event.tool("Bash", NOW - 5000, session="s2")
    assert firing(root, "SessionEnd", last=NOW - 8000)[0]["firing"] == hb.NOT_CHECKED


def test_a_session_that_ended_before_this_launch_is_not_held_against_it(root, raise_event):
    raise_event.tool("Bash", LAUNCH - 900, session="s1")
    raise_event.tool("Bash", LAUNCH + 100, session="s2")
    assert firing(root, "SessionEnd", last=LAUNCH - 5000)[0]["firing"] == hb.NOT_CHECKED


def test_overlapping_sessions_do_not_prove_an_end(root, raise_event):
    raise_event.tool("Bash", NOW - 9000, session="s1")
    raise_event.tool("Bash", NOW - 8000, session="s2")
    raise_event.tool("Bash", NOW - 100, session="s1")
    assert firing(root, "SessionEnd", last=LAUNCH - 5000)[0]["firing"] == hb.NOT_CHECKED


def test_an_end_whose_reason_the_matcher_may_exclude_is_unknown(root, raise_event):
    raise_event.tool("Bash", NOW - 9000, session="s1")
    raise_event.tool("Bash", NOW - 5000, session="s2")
    assert firing(root, "SessionEnd", "logout", last=LAUNCH - 5000)[0]["firing"] == "unknown"


# --- SessionStart -----------------------------------------------------------------

def test_a_long_session_does_not_make_its_start_hook_silent(root, raise_event):
    raise_event.tool("Bash", NOW - 100)
    assert firing(root, "SessionStart", last=LAUNCH - 5)[0]["firing"] == hb.NOT_CHECKED
    # Control: the same launch, and the last receipt is from long before it.
    assert firing(root, "SessionStart", last=LAUNCH - 5000)[0]["firing"] == "silent"
    assert firing(root, "SessionStart", why=NO_RECEIPT)[0]["firing"] == "silent"


# --- tool events ------------------------------------------------------------------

@pytest.mark.parametrize("last,why", [(LAUNCH + 10, ""), (None, NO_RECEIPT)])
def test_unmatched_tools_do_not_make_an_edit_hook_silent(root, raise_event, last, why):
    raise_event.tool("Bash", NOW - 100)
    raise_event.tool("NotebookEdit", NOW - 90)
    item, res = firing(root, "PreToolUse", EDIT, last=last, why=why)
    assert (item["firing"], item["eligibility"]) == (hb.NOT_CHECKED, "none")
    assert res.exit_code == 0


@pytest.mark.parametrize("last,why", [(LAUNCH + 10, ""), (None, NO_RECEIPT)])
def test_control_a_matched_tool_without_a_receipt_IS_silent(root, raise_event, last, why):
    raise_event.tool("Edit", NOW - 9000)
    raise_event.tool("Bash", NOW - 100)
    item, res = firing(root, "PreToolUse", EDIT, last=last, why=why)
    assert (item["firing"], item["eligibility"]) == ("silent", "observed")
    assert item["opportunity"] == {"at": NOW - 9000, "agent": "alice",
                                   "event": "PreToolUse", "tool": "Edit"}
    assert "alice raised PreToolUse (Edit)" in item["detail"]
    assert res.exit_code == 1 and res.summary()["firing_silent"] == 1


def test_the_receipt_for_the_newest_edit_covers_it(root, raise_event):
    """Receipts are often whole seconds, so one can read as older than its own event."""
    raise_event.tool("Edit", NOW - 9000 + 0.6)
    assert firing(root, "PreToolUse", EDIT, last=NOW - 9000)[0]["firing"] == hb.NOT_CHECKED


def test_an_edit_whose_hook_may_still_be_running_is_not_yet_silent(root, raise_event):
    raise_event("PreToolUse", NOW - 1, "Edit")
    assert firing(root, "PreToolUse", EDIT, last=LAUNCH + 10)[0]["firing"] == hb.NOT_CHECKED


def test_an_edit_before_this_launch_is_not_held_against_it(root, raise_event):
    raise_event.tool("Edit", LAUNCH - 100)
    raise_event.tool("Bash", NOW - 100)
    assert firing(root, "PreToolUse", EDIT, last=LAUNCH - 5000)[0]["firing"] == hb.NOT_CHECKED


def test_success_and_failure_hooks_are_owed_only_their_own_event(root, raise_event):
    raise_event.tool("Bash", NOW - 100, failed=True)
    raise_event.tool("Read", NOW - 70)
    assert firing(root, "PostToolUse", "Bash", last=LAUNCH)[0]["firing"] == hb.NOT_CHECKED
    assert firing(root, "PostToolUseFailure", "Bash", last=LAUNCH)[0]["firing"] == "silent"
    # A completed call that reports an error raised PostToolUse, not the failure event.
    raise_event("PostToolUse", NOW - 80, "Write", tool_response={"is_error": True})
    assert firing(root, "PostToolUse", "Write", last=LAUNCH)[0]["firing"] == "silent"
    assert firing(root, "PostToolUseFailure", "Write", last=LAUNCH)[0]["firing"] == hb.NOT_CHECKED


def test_one_agents_miss_is_attributed_to_that_agent(root, raise_event):
    raise_event.tool("Bash", NOW - 100)
    raise_event.tool("Edit", NOW - 200, agent="bob", session="b1")
    item, _ = firing(root, "PreToolUse", EDIT, last=LAUNCH, agents=("alice", "bob"))
    assert item["firing"] == "silent" and item["opportunity"]["agent"] == "bob"
    assert "alice" not in item["detail"]


# --- UNKNOWN stays unknown ----------------------------------------------------------

def test_no_readable_record_is_unknown(root):
    item, res = firing(root, "PreToolUse", EDIT, last=LAUNCH)
    assert (item["firing"], item["eligibility"]) == ("unknown", "unknown") and res.exit_code == 2


def test_calls_recorded_without_their_start_are_unknown(root, raise_event):
    raise_event("PostToolUse", NOW - 100, "Bash", tool_response={})
    assert firing(root, "PreToolUse", EDIT, last=LAUNCH)[0]["firing"] == "unknown"


@pytest.mark.parametrize("event", ["PreToolUse", "PostToolUseFailure"])
def test_a_call_that_straddles_the_receipt_is_not_a_missing_start(root, raise_event, event):
    """Edit, run the tests, stop: the tests began before the cutoff and ended after it."""
    last = NOW - 9000
    raise_event.tool("Edit", last)
    raise_event("PreToolUse", last + 20, "Bash", call="long")
    raise_event("PostToolUse", last + 80, "Bash", call="long", tool_response={"ok": True})
    item, res = firing(root, event, EDIT, last=last)
    assert (item["firing"], item["eligibility"]) == (hb.NOT_CHECKED, "none")
    assert res.exit_code == 0
    # Control: a later call whose start really was not recorded.
    raise_event("PostToolUse", last + 90, "Bash", tool_response={"ok": True})
    assert firing(root, event, EDIT, last=last)[0]["firing"] == "unknown"


def test_a_call_that_straddles_the_receipt_does_not_hide_a_later_miss(root, raise_event):
    last = NOW - 9000
    raise_event("PreToolUse", last + 20, "Bash", call="long")
    raise_event("PostToolUse", last + 80, "Bash", call="long", tool_response={"ok": True})
    raise_event.tool("Edit", last + 200)
    assert firing(root, "PreToolUse", EDIT, last=last)[0]["firing"] == "silent"


def test_a_codex_edit_is_unknown_to_a_matcher_written_for_edit(root, raise_event):
    raise_event.tool("Bash", NOW - 200)
    assert firing(root, "PreToolUse", EDIT, last=LAUNCH, harness="codex")[0]["firing"] == hb.NOT_CHECKED
    raise_event.tool("apply_patch", NOW - 100)
    item, res = firing(root, "PreToolUse", EDIT, last=LAUNCH, harness="codex")
    assert (item["firing"], item["eligibility"]) == ("unknown", "unknown") and res.exit_code == 2
    # Controls: a matcher naming the recorded tool is decided, and so is one that
    # selects no edit at all.
    assert firing(root, "PreToolUse", "apply_patch", last=LAUNCH, harness="codex")[0]["firing"] == "silent"
    assert firing(root, "PreToolUse", "Read", last=LAUNCH, harness="codex")[0]["firing"] == hb.NOT_CHECKED


def test_a_matcher_that_cannot_be_evaluated_is_unknown(root, raise_event):
    raise_event.tool("Bash", NOW - 100)
    assert firing(root, "PreToolUse", "Edit(", last=LAUNCH)[0]["firing"] == "unknown"


def test_an_event_nothing_records_is_unknown_only_while_the_agent_works(root, raise_event):
    raise_event.tool("Bash", LAUNCH - 100)
    assert firing(root, "PreCompact", last=LAUNCH)[0]["firing"] == hb.NOT_CHECKED
    raise_event.tool("Bash", NOW - 100)
    assert firing(root, "PreCompact", last=LAUNCH)[0]["firing"] == "unknown"


def test_no_receipt_and_no_launch_time_is_unknown(root, raise_event):
    raise_event.tool("Edit", NOW - 100)
    raise_event("Stop", NOW - 90)
    for event, matcher in (("PreToolUse", EDIT), ("Stop", None)):
        assert firing(root, event, matcher, why=NO_RECEIPT, launched_at=None)[0]["firing"] == "unknown"


# --- Stop -------------------------------------------------------------------------

def test_stop_is_owed_a_receipt_only_after_a_stop(root, raise_event):
    raise_event.tool("Bash", NOW - 100)
    assert firing(root, "Stop", why=NO_RECEIPT)[0]["firing"] == hb.NOT_CHECKED
    raise_event("Stop", NOW - 9000)
    assert firing(root, "Stop", why=NO_RECEIPT)[0]["firing"] == "silent"
    assert firing(root, "Stop", last=NOW - 9002)[0]["firing"] == hb.NOT_CHECKED


# --- what the evidence command says -----------------------------------------------------

def said(script):
    return hb._run_evidence(script)[1].kind


def test_the_evidence_runner_tells_off_from_absent_from_broken():
    assert said("echo 'Error: capture off: plan is not applied' >&2; exit 1") == "off"
    assert said("echo 'Error: No such file or directory (os error 2)' >&2; exit 1") == "no-receipt"
    assert said("echo 'no receipt for Stop' >&2; exit 1") == "no-receipt"
    assert said("exit 1") == "unknown"
    assert said("echo 'Error: receipt does not match' >&2; exit 1") == "unknown"
    # The same words as the cause of another failure do not say which file is missing.
    assert said("printf 'Error: load plan\\n\\nCaused by:\\n    No such file or directory "
                "(os error 2)\\n' >&2; exit 1") == "unknown"
    assert said("/nonexistent/evidence-command") == "unknown"


def test_capture_off_fails_even_with_no_eligible_event(root, raise_event):
    raise_event.tool("Bash", NOW - 100)
    why = hb._run_evidence("echo 'Error: capture off: plan is applying' >&2; exit 1")[1]
    item, res = firing(root, "SessionEnd", why=why)
    assert item["firing"] == hb.CAPTURE_OFF and "plan is applying" in item["detail"]
    assert res.exit_code == 1 and res.summary()["firing_capture_off"] == 1


# --- the command itself ---------------------------------------------------------------

@pytest.mark.parametrize("evidence,tools,line,code", [
    ("echo 'capture off: plan is applying' >&2; exit 1", ["Bash"], "CAPTURE-OFF", 1),
    ("echo 'no receipt' >&2; exit 1", ["Bash", "Edit"], "SILENT", 1),
    ("exit 3", ["Bash", "Edit"], "CANNOT-TELL", 2),
    ("echo 'no receipt' >&2; exit 1", ["Bash"], None, 0),
])
def test_hooks_check_command_end_to_end(root, raise_event, monkeypatch, capsys, evidence, tools, line, code):
    import os
    import time
    now = time.time()
    register(root, bundle(hooks=[{"event": "PreToolUse", "matcher": EDIT, "command": CMD,
                                  "harnesses": ["claude"],
                                  "evidence": {"command": evidence, "max_age_seconds": 3600}}]))
    path = emit(root, "claude", "worker")
    launches = FilesLaunches(root / "launched")
    launches.record("alice", path)
    os.utime(root / "launched" / "alice.json", (now - 7200, now - 7200))
    for t in tools:
        raise_event.tool(t, now - 600)
    monkeypatch.setattr(stats.time, "time", lambda: now)
    (root / "crew").mkdir()
    (root / "crew" / "alice.json").write_text(json.dumps({"role": "worker", "pane": "%1"}))

    class Panes:
        def cmdline(self, pane):
            return f"claude --settings {path}"
    monkeypatch.setattr(cli, "_panes", lambda a: Panes())
    # Only the registered bundle is under test, not the hooks st emits for itself.
    monkeypatch.setattr("shantytown.runtime.builtin_hook_bundles", lambda root: [])
    argv = ["--root", str(root), "ops", "hooks", "check"]
    assert cli.main(argv) == code
    out = capsys.readouterr().out
    lines = [ln for ln in out.splitlines() if ln.startswith(("SILENT", "CAPTURE-OFF", "CANNOT-TELL"))]
    assert [ln.split()[0] for ln in lines] == ([line] if line else [])
    assert cli.main([*argv, "--json"]) == code
    assert json.loads(capsys.readouterr().out)["exit"] == code
