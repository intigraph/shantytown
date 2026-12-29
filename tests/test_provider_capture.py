"""Exercise projected capture commands with synthetic calls and private stores."""
from contextlib import closing
import json
import re
import shutil
import subprocess
import tomllib
from uuid import uuid4

import pytest

from shantytown import agy_hooks, codex, harness, hook_bundles, stats


@pytest.fixture(params=["claude", "codex", "agy"])
def trace(request, tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    provider = request.param
    source = "codex" if provider == "codex" else "claude-code"
    ingest = f"dp ingest --source {source}"
    events = ["PostToolUse"]
    if provider == "claude":
        events.append("PostToolUseFailure")
    bundle = tmp_path / "bundle.json"
    bundle.write_text(json.dumps({
        "schema": hook_bundles.SCHEMA, "name": "fixture", "version": "1.0.0",
        "owner": "fixture", "roles": ["*"],
        "hooks": [{"event": e, "matcher": ".*", "command": ingest,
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
        if command == ingest:
            calls.append(payload)
        if "shantytown.stats capture" in command:
            captures.append(payload)
        return 0, "", ""

    for failed in (False, True):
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
                       "tool_use_id": str(uuid4()), "tool_name": "Bash",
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
        agy_hooks.dispatch("Stop", {"conversationId": session}, settings, runner=observe)
    else:
        for group in hooks["Stop"]:
            for hook in group["hooks"]:
                observe(hook["command"], {"session_id": session, "hook_event_name": "Stop"},
                        None, None)
    return provider, source, session, calls, captures


def test_capture_once_per_event(trace, tmp_path):
    provider, _, session, calls, captures = trace
    assert len(calls) == 2
    assert captures[:-1] == calls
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
            assert dict(outcomes) == {calls[0]["tool_use_id"]: "success",
                                      calls[1]["tool_use_id"]: "failed"}


@pytest.mark.skipif(not shutil.which("dp"), reason="optional Desire Path CLI")
def test_isolated_ingestion(trace, tmp_path):
    provider, source, session, calls, _ = trace

    def dp(*args, payload=None):
        return subprocess.run(
            [shutil.which("dp"), *args], cwd=tmp_path, env={"HOME": str(tmp_path)},
            input=json.dumps(payload), text=True, capture_output=True, check=True,
        ).stdout

    dp("migrate")
    for payload in calls:
        dp("ingest", "--source", source, payload=payload)
    exported = dp("export", "--type", "invocations")
    assert "omitted-fixture-argument" not in exported
    rows = [json.loads(line) for line in exported.splitlines()]
    assert len(rows) == 2
    assert len({r["id"] for r in rows}) == 2
    assert all(r["instance_id"] == session and r["source"] == source for r in rows)
    if provider == "agy":
        # The bridge supplies nested error evidence but no native call ID.
        assert sorted(r["metadata"]["tool_response"]["error"] for r in rows) == [
            "", "fixture failure"]
        assert all("tool_use_id" not in r["metadata"] for r in rows)
    else:
        assert {r["metadata"]["tool_use_id"]: r["is_error"] for r in rows} == {
            calls[0]["tool_use_id"]: False, calls[1]["tool_use_id"]: True}
