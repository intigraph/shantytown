"""Exercise projected capture commands with synthetic calls and private stores."""
from contextlib import closing
import json
import re
import tomllib
from uuid import uuid4

import pytest

from shantytown import agy_hooks, codex, harness, hook_bundles, stats


@pytest.fixture(params=["claude", "codex", "agy"])
def trace(request, tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    provider = request.param
    probe = "fixture-observe-tool"
    events = ["PostToolUse"]
    if provider == "claude":
        events.append("PostToolUseFailure")
    bundle = tmp_path / "bundle.json"
    bundle.write_text(json.dumps({
        "schema": hook_bundles.SCHEMA, "name": "fixture", "version": "1.0.0",
        "owner": "fixture", "roles": ["*"],
        "hooks": [{"event": e, "matcher": ".*", "command": probe,
                   "harnesses": [provider]} for e in events],
    }))
    hook_bundles.register(tmp_path, bundle)
    program = harness.get(provider)
    rendered = program.render(program.settings("worker", tmp_path), root=tmp_path)
    if provider == "codex":
        hooks = tomllib.loads(codex.with_workspace_hooks(rendered, "worker", tmp_path))["hooks"]
    else:
        hooks = json.loads(rendered)["hooks"]
    settings = tmp_path / "settings.json"
    settings.write_text(rendered)
    session = str(uuid4())
    calls = []
    captures = []

    def observe(command, payload, timeout, env):
        if command == probe:
            # AGY exposes no call ID. Keep the fixture identity outside the
            # payload so stats sees exactly what the bridge delivered.
            calls.append((call_id, payload))
        if "shantytown.stats capture" in command:
            captures.append(payload)
        return 0, "", ""

    call_ids = [str(uuid4()), str(uuid4())]
    for failed, call_id in zip((False, True), call_ids, strict=True):
        command = ("false" if failed else "true") + " omitted-fixture-argument"
        error = "fixture failure" if failed else ""
        if provider == "agy":
            agy_hooks.dispatch("PostToolUse", {
                "conversationId": session, "error": error,
                "toolCall": {"name": "run_command", "args": {"CommandLine": command}},
            }, settings, runner=observe)
        else:
            event = events[-1] if failed else events[0]
            payload = {"hook_event_name": event, "session_id": session,
                       "tool_use_id": call_id, "tool_name": "Bash",
                       "tool_input": {"command": command},
                       "tool_response": {"exit_code": int(failed)}}
            if failed:
                payload["error"] = error
            for group in hooks[event]:
                if not re.search(group.get("matcher", ".*"), "Bash"):
                    continue
                for hook in group["hooks"]:
                    observe(hook["command"], payload, None, None)
    if provider == "agy":
        agy_hooks.dispatch("Stop", {
            "conversationId": session, "fullyIdle": True, "terminationReason": "NO_TOOL_CALL",
        }, settings, runner=observe)
    else:
        for group in hooks["Stop"]:
            for hook in group["hooks"]:
                observe(hook["command"], {"session_id": session, "hook_event_name": "Stop"},
                        None, None)
    return provider, call_ids, session, calls, captures


def test_capture_once_per_event(trace, tmp_path):
    provider, call_ids, session, calls, captures = trace
    assert len(set(call_ids)) == 2
    assert [identity for identity, _ in calls] == call_ids
    assert captures[:-1] == [payload for _, payload in calls]
    assert all(payload["session_id"] == session for payload in captures)
    if provider == "agy":
        assert [payload["tool_response"]["error"] for _, payload in calls] == [
            "", "fixture failure"]
    else:
        assert [payload["tool_use_id"] for _, payload in calls] == call_ids
    assert captures[-1]["hook_event_name"] == "Stop"
    for payload in captures:
        stats.capture(tmp_path, payload)
    with closing(stats._db(tmp_path)) as db:
        # Legacy events skip the separate failure hook. Its outcome is
        # retained by call ID alongside the normal call.
        expected = [("tool",)] * (1 if provider == "claude" else 2) + [("stop",)]
        assert db.execute("SELECT kind FROM events WHERE session=? ORDER BY rowid",
                          (session,)).fetchall() == expected
        if provider != "agy":
            outcomes = db.execute("SELECT call_id, state FROM tool_outcomes WHERE session=?",
                                  (session,)).fetchall()
            assert sorted(outcomes) == sorted([(call_ids[0], "success"), (call_ids[1], "failed")])
