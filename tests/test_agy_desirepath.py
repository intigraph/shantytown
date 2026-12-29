"""Synthetic completions only, with a private store when native dp is available."""
import json
from pathlib import Path
import shutil
import subprocess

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
                   "command": "dp ingest --source claude-code"}],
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

    def runner(command, payload, timeout, env):
        if command == "dp sources --json":
            assert payload == {}
            return 0, '[{"name":"agy"}]', ""
        if not command.startswith("dp "):
            return 0, "", ""
        assert command == "dp ingest --source agy --json"
        assert env["QUIPU_HARNESS"] == "agy"
        calls.append(payload)
        return 0, json.dumps({
            "id": str(len(calls)), "source": "agy", "instance_id": "session",
            "tool_name": "Bash", "is_error": len(calls) == 2,
            "metadata": {"tool_use_id": payload["tool_use_id"]},
        }), ""

    for failed in (False, True):
        agy_hooks.dispatch("PostToolUse", native(failed), settings, runner=runner)
    assert calls == [
        {"session_id": "session", "cwd": "/work", "tool_name": "Bash",
         "tool_use_id": call, "tool_input": {"command": cmd, "cwd": None},
         "hook_event_name": event, "tool_response": {"error": error}}
        for call, cmd, event, error in [
            ("first", "true", "PostToolUse", ""),
            ("second", "false", "PostToolUseFailure", "denied")]]


@pytest.mark.parametrize("probe,reply", [
    ('[{"name":"claude-code"}]', None), ("invalid", None), ("{}", None),
    ('[{"name":"agy"}]', ""), ('[{"name":"agy"}]', '{"source":"claude-code"}'),
])
def test_unavailable_or_dropped_is_visible(settings, probe, reply):
    settings.write_text(settings.read_text().replace("dp ingest --source claude-code",
                                                     "dp ingest --source agy"))
    commands = []

    def runner(command, payload, timeout, env):
        if not command.startswith("dp "):
            return 0, "", ""
        commands.append(command)
        return 0, probe if len(commands) == 1 else reply, "private"

    with pytest.raises(agy_hooks.IngestError, match="dp"):
        agy_hooks.dispatch("PostToolUse", native(), settings, runner=runner)
    assert commands == ["dp sources --json"] + (
        [] if reply is None else ["dp ingest --source agy --json"])


@pytest.mark.parametrize("bad", [{"conversationId": ""}, {"error": []},
                                 {"toolCallId": "conflict"}, {"toolCall": {"name": "Read"}}])
def test_bad_identity_or_error_never_ingested(settings, bad):
    def runner(command, *args):
        assert not command.startswith("dp ")
        return 0, "", ""

    with pytest.raises(ValueError):
        agy_hooks.dispatch("PostToolUse", native() | bad, settings, runner=runner)


def test_native_store(settings, tmp_path):
    binary = shutil.which("dp")
    if not binary:
        pytest.skip("optional dp unavailable")
    env = {"HOME": str(tmp_path), "DP_QUIPU_REVIEW": "0"}

    def dp(*args):
        return subprocess.run([binary, *args], env=env, cwd=tmp_path, check=True,
                              text=True, capture_output=True).stdout

    if not any(s["name"] == "agy" for s in json.loads(dp("sources", "--json"))):
        pytest.skip("optional dp lacks agy")
    dp("migrate")

    def runner(command, payload, timeout, _env):
        if not command.startswith("dp "):
            return 0, "", ""
        return agy_hooks.execute(command, payload, timeout,
                                 dict(env, PATH=str(Path(binary).parent)))

    for failed in (False, True):
        agy_hooks.dispatch("PostToolUse", native(failed), settings, runner=runner)
    exported = dp("export", "--type", "invocations")
    rows = [json.loads(line) for line in exported.splitlines()]
    assert len(rows) == len({r["id"] for r in rows}) == 2
    assert all((r["source"], r["instance_id"], r["cwd"], r["tool_name"]) ==
               ("agy", "session", "/work", "Bash") for r in rows)
    assert {r["metadata"]["tool_use_id"]: (r["is_error"], r.get("error")) for r in rows} == {
        "first": (False, None), "second": (True, "denied")}
    desires = dp("export", "--type", "desires")
    desire, = map(json.loads, desires.splitlines())
    assert desire["source"] == "agy" and desire["metadata"]["tool_use_id"] == "second"
    assert "private" not in exported + desires
