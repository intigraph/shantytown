"""Offline worker contracts. Never run an emitted hook or start a provider."""
import json
import shlex
import sqlite3
from contextlib import closing
import tomllib
from unittest.mock import Mock

import pytest

from shantytown import (agy, agy_hooks, claude_submission, cli, codex,
                        codex_submission, ephemeral, job_usage, provision, tool_outcomes)
from shantytown.harness import get
from shantytown.protocols import Agent
from shantytown.runtime import ClaudeRuntime


@pytest.fixture(autouse=True)
def offline_interpreter(monkeypatch):
    # Rendering normally probes the installed interpreter in a child process.
    monkeypatch.setattr("shantytown.runtime._hook_interpreter", lambda: "fixture-python")


def commands(groups, matcher=None):
    return [hook["command"] for group in groups
            if matcher is None or group.get("matcher") == matcher
            for hook in group["hooks"]]


@pytest.mark.parametrize("name", ["claude", "codex", "agy"])
def test_worker_carriers(tmp_path, monkeypatch, name):
    monkeypatch.setenv("SHANTY_BASH_GUARD", "fixture-guard")
    program = get(name)
    text = program.render(program.settings("worker", tmp_path))
    if name == "codex":
        text = codex.with_workspace_hooks(text, "worker", tmp_path)
        hooks = tomllib.loads(text)["hooks"]
    else:
        hooks = json.loads(text)["hooks"]
    if name == "claude":
        workspace = provision._with_precompact_hook("{}", "worker", tmp_path)
        assert "shantytown.precompact" in commands(json.loads(workspace)["hooks"]["PreCompact"])[0]
    if name == "agy":
        path = tmp_path / "worker settings.json"
        path.write_text(text)
        program.provision(path, root=tmp_path, workspaces=[tmp_path])
        assert "hooks" not in json.loads(agy.native_settings_path(path).read_text())
        native = json.loads((tmp_path / ".agents/hooks.json").read_text())["shantytown"]
        assert set(native) == {"SessionStart", "PreInvocation", "PreToolUse", "PostToolUse", "Stop"}
        for event, groups in native.items():
            if event in ("PreToolUse", "PostToolUse"):
                command, = commands(groups, ".*")
            else:
                command = groups[0]["command"]
            assert shlex.split(command)[1:] == [
                "-m", "shantytown.agy_hooks", "--settings", str(path.resolve()), "--event", event]
        # Inherited commands with no corresponding native event are unreachable.
        assert {"StopFailure", "PostToolUseFailure"} <= hooks.keys()
    elif name == "codex":
        assert {"StopFailure", "PreCompact"}.isdisjoint(hooks)
    else:
        assert any("shantytown.stop_failure" in c for c in commands(hooks["StopFailure"]))

    assert any("shantytown.resume_brief" in c for c in commands(hooks["SessionStart"]))
    assert any("shantytown.incident_recall" in c for c in commands(hooks["UserPromptSubmit"]))
    assert "fixture-guard" in commands(hooks["PreToolUse"], "Bash")
    assert bool(commands(hooks["PreToolUse"], "Edit|Write|MultiEdit")) == (name != "codex")
    for event in ("PreToolUse", "PostToolUse", "PostToolUseFailure", "Stop"):
        captures = [c for c in commands(hooks[event]) if "shantytown.stats capture" in c]
        if name == "agy" and event in ("PostToolUse", "Stop"):
            # Older builders repeat the same command. test_provider_capture
            # enforces one invocation per event with the deduplicated builder.
            assert len(set(captures)) == 1
        else:
            assert len(captures) == 1
    assert program.read_stop_directions(text) == {"send"}
    assert program.hooks(Agent("local", harness=name)).blocking_stop is (name != "agy")


@pytest.fixture
def bridge(tmp_path, monkeypatch):
    monkeypatch.setenv("SHANTY_ROOT", str(tmp_path))
    monkeypatch.setenv("SHANTY_AGENT", "local")
    monkeypatch.setenv("SHANTY_BASH_GUARD", "fixture-guard")
    program = get("agy")
    path = tmp_path / "settings.json"
    path.write_text(program.render(program.settings("worker", tmp_path)))
    program.provision(path, root=tmp_path, workspaces=[tmp_path])
    return path, {"conversationId": "conversation", "workspacePaths": [str(tmp_path)]}


def test_agy_start_requires_current_process_and_projection(bridge, tmp_path, monkeypatch):
    path, native = bridge
    monkeypatch.setattr(agy_hooks, "native_process", lambda: (42, "start"))
    monkeypatch.setattr(agy, "process_identity", lambda pid: "start" if pid == 42 else None)
    launch = f"SHANTY_AGY_RECEIPT={shlex.quote(str(agy.receipt_path(tmp_path, 'local')))} agy"
    assert not agy.live_proof(launch, path)
    agy_hooks.dispatch("SessionStart", native, path, runner=lambda *args: (0, "", ""))
    assert agy.live_proof(launch, path)
    monkeypatch.setattr(agy, "process_identity", lambda pid: "reused")
    assert not agy.live_proof(launch, path)
    monkeypatch.setattr(agy, "process_identity", lambda pid: "start")
    (tmp_path / ".agents/hooks.json").write_text("{}")
    assert not agy.live_proof(launch, path)
    with pytest.raises(ValueError, match="projection"):
        agy_hooks.dispatch("SessionStart", native, path, runner=Mock(side_effect=AssertionError))


def test_agy_164_workspace_trust_is_still_blocked(bridge, tmp_path, monkeypatch):
    # The accepting row is ABOVE the cursor. Do not simulate a successful wrap.
    screen = "  Yes, I trust this folder\n❯ No, exit\n"
    panes = Mock()
    panes.capture.return_value = screen
    runtime = ClaudeRuntime(panes, None, root=tmp_path)
    monkeypatch.setattr(cli, "_LIVE_DELAY", 0)
    monkeypatch.setattr(cli, "_LIVE_ATTEMPTS", 2)
    notes = []
    assert runtime.trust_prompt(screen) and not runtime.trust_selected(screen)
    assert not cli._observe_live(runtime, panes, "fixture", Agent("local", harness="agy", workspace=str(tmp_path)),
                                 trust_guard=lambda: "", note=notes.append)
    assert any("unverified workspace" in note or "never selected" in note for note in notes)
    panes.submit.assert_not_called()
    panes.send.assert_not_called()
    assert not agy.receipt_path(tmp_path, "local").exists()


def test_agy_prompt_is_first_invocation_only(bridge):
    path, native = bridge
    native.update(lastUserInput="fixture", invocationNum=0)
    runner = Mock(return_value=(0, '{"systemMessage":"hint"}', ""))
    result = agy_hooks.dispatch("PreInvocation", native, path, runner=runner)
    assert result == {"injectSteps": [{"systemMessage": {"systemMessage": "hint"}}]}
    payload = runner.call_args.args[1]
    assert (payload["hook_event_name"], payload["prompt"]) == ("UserPromptSubmit", "fixture")
    native["invocationNum"] = 1
    assert agy_hooks.dispatch("PreInvocation", native, path, runner=runner) == {}
    runner.assert_called_once()


@pytest.mark.parametrize("reply, expected", [
    ((0, "", ""), {"decision": "allow"}),
    ((2, "", "blocked"), {"decision": "deny", "reason": "blocked"}),
    ((0, json.dumps({"hookSpecificOutput": {"permissionDecision": "deny",
                                           "permissionDecisionReason": "policy"}}), ""),
     {"decision": "deny", "reason": "policy"}),
])
def test_agy_shell_guard_and_result(bridge, reply, expected):
    path, native = bridge
    native["toolCall"] = {"name": "run_command", "args": {"CommandLine": "echo fixture"}}
    guard = Mock(return_value=reply)

    def run(command, payload, timeout, env):
        if command == "fixture-guard":
            return guard(payload["tool_name"], payload["tool_input"]["command"])
        return 0, "", ""

    assert agy_hooks.dispatch("PreToolUse", native, path, runner=run) == expected
    guard.assert_called_once_with("Bash", "echo fixture")
    if expected["decision"] == "allow":
        runner = Mock(return_value=(0, "", ""))
        native["error"] = "failed"
        assert agy_hooks.dispatch("PostToolUse", native, path, runner=runner) == {}
        captures = [call for call in runner.call_args_list if "shantytown.stats capture" in call.args[0]]
        assert captures
        for call in captures:
            payload = call.args[1]
            assert payload["hook_event_name"] == "PostToolUse"
            assert payload["tool_response"] == {"error": "failed"}


@pytest.mark.parametrize("reason, idle", [("NO_TOOL_CALL", True), ("ERROR", True),
                                          ("NO_TOOL_CALL", False)])
def test_agy_stop_translation(bridge, reason, idle):
    path, native = bridge
    native.update(terminationReason=reason, fullyIdle=idle)

    active = []

    def run(command, payload, *args):
        if "shantytown.stop_event haul" in command:
            active.append(payload["stop_hook_active"])
            return 0, '{"decision":"block","reason":"more"}', ""
        return 0, "", ""

    answer = agy_hooks.dispatch("Stop", native, path, runner=run)
    expected = {"decision": "continue", "reason": "more"} if idle and reason == "NO_TOOL_CALL" else {}
    assert answer == expected
    if expected:
        assert agy_hooks.dispatch("Stop", native, path, runner=run) == {}
        assert active == [False, True]


@pytest.mark.parametrize("provider", [claude_submission, codex_submission])
def test_recover_exact_native_prompt_once(provider):
    session = "00000000-0000-4000-8000-000000000001"
    turn = "00000000-0000-4000-8000-000000000002"
    at = "2024-01-01T00:00:00Z"
    if provider is claude_submission:
        rows = [dict(type="user", sessionId=session, uuid=turn, timestamp=at,
                     message=dict(role="user", content="fixture"))]
        kind = "claude-native-user"
    else:
        item = dict(type="UserMessage", content=[dict(type="text", text="fixture")])
        rows = [dict(type="event_msg", timestamp=at, payload=dict(
            type=event, thread_id=session, turn_id=turn, **extra))
            for event, extra in [("task_started", {}), ("item_completed", {"item": item})]]
        kind = "codex-native-user"
    lines = list(map(json.dumps, rows))
    proof = provider.native_proof(lines, "fixture", session, 0)
    assert (proof["kind"], proof["session"]) == (kind, session)
    assert provider.native_proof(lines, "fixture", turn, 0) is None
    assert provider.native_proof(lines, "other", session, 0) is None
    assert provider.native_proof(lines, "fixture", session, 1704067201) is None
    assert provider.native_proof(lines + lines[-1:], "fixture", session, 0) is None
    assert provider.native_proof(lines[1:], "fixture", session, 0) is None


@pytest.mark.parametrize("name", ["claude", "codex", "agy"])
def test_stop_counts_a_turn_only_first_result_wins(tmp_path, monkeypatch, name):
    # Exercise the common ledger after admission, independent of launch support.
    monkeypatch.setattr(job_usage, "collect", lambda *args, **kwargs: None)
    monkeypatch.setattr(ephemeral, "first_commit_at", lambda *args: None)
    job = "eph-task-abcdef"
    ephemeral.write(tmp_path, dict(name=job, job="task", harness=name, state=ephemeral.LIVE,
                                   result=None, deadline=None, max_turns=3, turns=0))
    assert ephemeral.on_stop(tmp_path, job, None, 1) == ""
    row = ephemeral.read(tmp_path, job)
    assert row["turns"] == 1 and row["result"] is None
    reported = ephemeral.record_result(tmp_path, job, "done", "fixture", "report", 2)
    assert reported["terminal_turns"] == 2
    assert reported["result"]["cause"] == "report"
    ephemeral.record_result(tmp_path, job, "failed", "late", "timeout", 3)
    assert ephemeral.read(tmp_path, job)["result"] == reported["result"]


@pytest.mark.parametrize("key", ["tool_use_id", "tool_call_id"])
@pytest.mark.parametrize("event, response, state", [
    ("PostToolUse", {"exit_code": 0}, "success"),
    ("PostToolUseFailure", None, "failed"),
    ("PostToolUse", None, "unknown"),
])
def test_capture_requires_matching_call_identity(key, event, response, state):
    base = {"session_id": "session", "tool_name": "Bash", key: "call"}
    pre = dict(base, hook_event_name="PreToolUse")
    post = dict(base, hook_event_name=event, tool_response=response)
    with closing(sqlite3.connect(":memory:")) as conn:
        tool_outcomes.capture(conn, pre, 1, "local")
        tool_outcomes.capture(conn, {**post, key: "other"}, 2, "local")
        query = "SELECT started, ended, state FROM tool_outcomes WHERE call_id='call'"
        assert conn.execute(query).fetchone() == (1, None, "open")
        tool_outcomes.capture(conn, post, 3, "local")
        assert conn.execute(query).fetchone() == (1, 3, state)

        # AGY translation drops call identity even when the input carries an ID.
        native = {"conversationId": "session", key: "agy-call",
                  "toolCall": {"name": "run_command", "args": {"CommandLine": "true"}}}
        for phase in ("PreToolUse", "PostToolUse"):
            payload = agy_hooks.translated(phase, native)
            assert not (payload.get("tool_use_id") or payload.get("tool_call_id"))
            tool_outcomes.capture(conn, payload, 4, "local")
        assert conn.execute("SELECT count(*) FROM tool_outcomes").fetchone() == (2,)
