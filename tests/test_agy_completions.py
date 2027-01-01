"""Exercise provider registration through rendered AGY settings."""
import json

import pytest

from shantytown import agy_hooks, harness, hook_bundles, tool_outcomes


@pytest.fixture
def settings(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    bundle = tmp_path / "fixture.json"
    bundle.write_text(json.dumps({
        "schema": hook_bundles.SCHEMA, "name": "fixture", "version": "1",
        "owner": "fixture", "roles": ["*"],
        "hooks": [{"event": "PostToolUse", "harnesses": ["agy"],
                   "payload": "agy-completion-v1", "command": "fixture record"}],
    }))
    hook_bundles.register(tmp_path, bundle)
    program = harness.get("agy")
    path = tmp_path / "settings.json"
    path.write_text(program.render(program.settings("worker", tmp_path)))
    return path


def native(failed=False):
    return {"conversationId": "session", "workspacePaths": ["/work"],
            "toolCall": {"name": "run_command", "id": "second" if failed else "first",
                         "args": {"CommandLine": "false" if failed else "true"}},
            "error": " denied " if failed else "", "lastUserInput": "private prompt",
            "transcriptPath": "private transcript", "toolResult": "private result",
            "output": "private output"}


def receipt(**changes):
    return json.dumps({"payload": "agy-completion-v1", "source": "agy",
                       "session_id": "session", "tool_use_id": "first",
                       "outcome": "success", "recorded": True} | changes)


def test_canonical_pair(settings):
    calls = []
    captures = []

    def runner(command, payload, timeout, env):
        if command != "fixture record":
            assert "shantytown.stats capture" in command
            captures.append(payload["tool_use_id"])
            return 0, "", ""
        assert env["QUIPU_HARNESS"] == "agy"
        assert env["QUIPU_SESSION"] == "session"
        calls.append(payload)
        failed = payload["hook_event_name"] == "PostToolUseFailure"
        return 0, receipt(tool_use_id=payload["tool_use_id"],
                          outcome="failure" if failed else "success"), ""

    for failed in (False, True):
        agy_hooks.dispatch("PostToolUse", native(failed), settings, runner=runner)
    assert captures == ["first", "second"]
    assert calls == [
        {"session_id": "session", "cwd": "/work", "tool_name": "Bash",
         "tool_use_id": call, "tool_input": {"command": cmd, "cwd": None},
         "hook_event_name": event, "tool_response": {"error": error}}
        for call, cmd, event, error in [
            ("first", "true", "PostToolUse", ""),
            ("second", "false", "PostToolUseFailure", "denied")]]


@pytest.mark.parametrize("extra, normalized, state, event, outcome", [
    ({}, "", "success", "PostToolUse", "success"),
    ({"error": ""}, "", "success", "PostToolUse", "success"),
    ({"error": " \t\n"}, "", "success", "PostToolUse", "success"),
    ({"error": " denied "}, "denied", "failed", "PostToolUseFailure", "failure"),
])
def test_stats_and_provider_agree(settings, extra, normalized, state, event, outcome):
    request = native()
    del request["error"]
    calls = []

    def runner(command, payload, *args):
        assert payload["tool_response"] == {"error": normalized}
        if command == "fixture record":
            calls.append("provider")
            assert payload["hook_event_name"] == event
            assert "private" not in json.dumps(payload)
            return 0, receipt(outcome=outcome), ""
        assert "shantytown.stats capture" in command
        calls.append("stats")
        assert payload["hook_event_name"] == "PostToolUse"
        assert tool_outcomes.end_state(payload) == state
        return 0, "", ""

    assert agy_hooks.dispatch("PostToolUse", request | extra, settings, runner=runner) == {}
    assert calls == ["stats", "provider"]


@pytest.mark.parametrize("error", [None, False, 0, [], {"detail": "private"}])
def test_invalid_error_never_reaches_any_hook(settings, error):
    with pytest.raises(agy_hooks.CompletionError, match="^invalid agy completion error$"):
        agy_hooks.dispatch("PostToolUse", native() | {"error": error}, settings,
                           runner=lambda *args: pytest.fail("hook executed"))


@pytest.mark.parametrize("bad", [{"conversationId": ""}, {"error": []},
                                 {"toolCallId": "conflict"}, {"toolCall": {"name": "Read"}}])
def test_bad_identity_or_error_never_ingested(settings, bad):
    def runner(command, *args):
        assert command != "fixture record"
        return 0, "", ""

    with pytest.raises(ValueError):
        agy_hooks.dispatch("PostToolUse", native() | bad, settings, runner=runner)


@pytest.mark.parametrize("stdout", [
    "", "private", "{}", "null", "[]", receipt(recorded=False), receipt(recorded=1),
    receipt(session_id="other"), receipt(tool_use_id="second"), receipt(outcome="failure"),
    receipt(source="foreign"), receipt(payload="unknown"), receipt(extra="private"),
    '{"source":"foreign",' + receipt()[1:],
])
def test_zero_exit_requires_matching_receipt(settings, stdout):
    calls = []

    def runner(command, *args):
        calls.append(command)
        return (0, stdout, "private") if command == "fixture record" else (0, "", "")

    with pytest.raises(agy_hooks.CompletionError, match="^invalid agy completion receipt$"):
        agy_hooks.dispatch("PostToolUse", native(), settings, runner=runner)
    assert calls.count("fixture record") == 1


def test_ordinary_command_is_opaque(settings):
    data = json.loads(settings.read_text())
    command = """env 'fixture' archive --source claude-code"""
    data["hooks"]["PostToolUse"].append({"hooks": [{"command": command}]})
    settings.write_text(json.dumps(data))
    calls = {}

    def runner(cmd, payload, *args):
        calls[cmd] = payload
        return 0, receipt() if cmd == "fixture record" else "", ""

    agy_hooks.dispatch("PostToolUse", native(), settings, runner=runner)
    assert calls[command]["prompt"] == "private prompt"
    assert "prompt" not in calls["fixture record"]
    assert any("shantytown.stats capture" in cmd for cmd in calls)


@pytest.mark.parametrize("command", ["env 'fixture' record", """sh -c 'fixture "record"'"""])
def test_unknown_contract_refused_before_execution(settings, command):
    data = json.loads(settings.read_text())
    data["hooks"]["PostToolUse"].append({"hooks": [{"command": command, "payload": "legacy"}]})
    settings.write_text(json.dumps(data))
    with pytest.raises(agy_hooks.CompletionError, match="unsupported"):
        agy_hooks.dispatch("PostToolUse", native(), settings,
                           runner=lambda *args: pytest.fail("hook executed"))


def test_duplicate_refused_before_execution(settings):
    data = json.loads(settings.read_text())
    groups = data["hooks"]["PostToolUse"]
    groups.append(groups[-1])
    settings.write_text(json.dumps(data))
    with pytest.raises(agy_hooks.CompletionError, match="duplicate"):
        agy_hooks.dispatch("PostToolUse", native(), settings,
                           runner=lambda *args: pytest.fail("hook executed"))


def test_provider_failure_is_visible_without_retry(settings):
    calls = []

    def runner(command, *args):
        calls.append(command)
        return (1, "private", "private") if command == "fixture record" else (0, "", "")

    with pytest.raises(agy_hooks.CompletionError, match="^agy completion hook failed$"):
        agy_hooks.dispatch("PostToolUse", native(), settings, runner=runner)
    assert calls.count("fixture record") == 1
    assert calls[-1] == "fixture record"


@pytest.mark.parametrize("bad", [{"harnesses": ["agy", "claude"]},
                                 {"event": "PreToolUse"}, {"payload": "unknown"}])
def test_completion_contract_is_scoped(bad):
    hook = {"event": "PostToolUse", "command": "fixture record",
            "harnesses": ["agy"], "payload": "agy-completion-v1"}
    errors = hook_bundles.validate({
        "schema": hook_bundles.SCHEMA, "name": "fixture", "version": "1",
        "owner": "fixture", "roles": ["*"], "hooks": [hook | bad],
    })
    assert any("payload" in error for error in errors)


def test_native_read_denial_and_invalid_receipt_have_distinct_exit_status(settings):
    import subprocess
    import sys

    data = json.loads(settings.read_text())
    data["hooks"]["PreToolUse"] = [
        {"matcher": "^Read$", "hooks": [{"command": """echo '{"continue":false}'"""}]}]
    data["hooks"]["PostToolUse"] = [
        {"hooks": [{"payload": "agy-completion-v1", "command": "echo private"}]}]
    settings.write_text(json.dumps(data))
    event = native() | {"toolCall": {"name": "read_file", "id": "first",
                                    "args": {"Path": "/work/file"}}}

    def invoke(stage):
        return subprocess.run(
            [sys.executable, "-m", "shantytown.agy_hooks", "--settings", str(settings),
             "--event", stage], input=json.dumps(event), text=True, capture_output=True,
            timeout=10)

    before = invoke("PreToolUse")
    assert before.returncode == 0
    assert json.loads(before.stdout)["decision"] == "deny"
    after = invoke("PostToolUse")
    assert after.returncode == 1
    assert json.loads(after.stdout) == {}
    assert after.stderr.strip() == "st agy hook: invalid agy completion receipt"


def test_failed_call_replayed_through_rendered_hooks(settings, tmp_path):
    import shlex
    import sqlite3
    import subprocess
    import sys

    # Lose the first receipt after recording, then return it on redelivery.
    provider = tmp_path / "provider.py"
    provider.write_text("""
import json
import sys
from pathlib import Path

payload = json.load(sys.stdin)
assert payload["hook_event_name"] == "PostToolUseFailure"
assert payload["tool_response"] == {"error": "denied"}
assert "private" not in json.dumps(payload)
saved = Path(__file__).with_suffix(".json")
if saved.exists():
    print(saved.read_text())
else:
    saved.write_text(json.dumps({
        "payload": "agy-completion-v1", "source": "agy", "recorded": True,
        "session_id": payload["session_id"], "tool_use_id": payload["tool_use_id"],
        "outcome": "failure",
    }))
""")
    data = json.loads(settings.read_text())
    for group in data["hooks"]["PostToolUse"]:
        for hook in group["hooks"]:
            if hook["command"] == "fixture record":
                hook["command"] = shlex.join([sys.executable, str(provider)])
    settings.write_text(json.dumps(data))

    for code in (1, 0):
        result = subprocess.run(
            [sys.executable, "-m", "shantytown.agy_hooks", "--settings", str(settings),
             "--event", "PostToolUse"], input=json.dumps(native(failed=True)),
            text=True, capture_output=True, timeout=15)
        assert result.returncode == code
        assert json.loads(result.stdout) == {}
        assert result.stderr.strip() == ("st agy hook: invalid agy completion receipt" if code else "")
        with sqlite3.connect(tmp_path / "stats.sqlite") as conn:
            assert conn.execute("SELECT session, tool FROM events").fetchall() == [("session", "Bash")]
            assert conn.execute("SELECT session, call_id, state FROM tool_outcomes").fetchall() == [
                ("session", "second", "failed")]
