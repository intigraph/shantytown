"""Exercise provider registration through rendered AGY settings."""
import json

import pytest

from shantytown import agy_hooks, harness, hook_bundles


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
        return 0, "private", ""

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


@pytest.mark.parametrize("bad", [{"conversationId": ""}, {"error": []},
                                 {"toolCallId": "conflict"}, {"toolCall": {"name": "Read"}}])
def test_bad_identity_or_error_never_ingested(settings, bad):
    def runner(command, *args):
        assert command != "fixture record"
        return 0, "", ""

    with pytest.raises(ValueError):
        agy_hooks.dispatch("PostToolUse", native() | bad, settings, runner=runner)


@pytest.mark.parametrize("command", [
    "dp ingest --source claude-code",
    "env dp 'ingest' --source claude-code",
    """sh -c '/bin/dp "ingest" --source="claude-code"'""",
    "env '/bin/dp' ingest --source agy",
])
def test_legacy_registration_refused_before_execution(settings, command):
    data = json.loads(settings.read_text())
    data["hooks"]["PostToolUse"].append({"hooks": [{"command": command}]})
    settings.write_text(json.dumps(data))
    with pytest.raises(agy_hooks.CompletionError, match="legacy"):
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
