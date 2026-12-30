"""Offline Stop composition. No emitted operator command is executed."""
import json
import shutil
import subprocess
import tomllib

import pytest

from shantytown import agy_hooks, codex, harness, hook_bundles as bundles, opencode, opencode_bridge


CAPTURE = "fixture-capture"
FEEDBACK = "fixture-feedback"
DENY = "fixture-deny"


def register(root, name, *hooks):
    path = root / f"{name}.json"
    path.write_text(json.dumps(dict(schema=bundles.SCHEMA, name=name, owner="fixture",
                                    version="1", roles=["worker"], hooks=hooks)))
    bundles.register(root, path)


def render(root, provider):
    adapter = harness.get(provider)
    path = root / "settings" / adapter.settings_name("worker")
    path.parent.mkdir(parents=True, exist_ok=True)
    text = adapter.render(adapter.settings("worker", root), root=root)
    if provider == "codex":
        text = codex.with_workspace_hooks(text, "worker", root)
        data = tomllib.loads(text)
    elif provider == "opencode":
        data = opencode.bridge_options(text)
    else:
        data = json.loads(text)
    path.write_text(text)
    return path, data["hooks"]


def commands(hooks, event):
    return [hook["command"] for group in hooks[event] for hook in group["hooks"]]


@pytest.fixture
def composed(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("SHANTY_STOP_CAPTURE", CAPTURE)
    register(tmp_path, "feedback", dict(event="Stop", command=FEEDBACK),
             dict(event="PreToolUse", matcher="Bash", command=DENY))
    return tmp_path


@pytest.mark.parametrize("provider", bundles.HARNESSES)
def test_independent_requests_and_missing_stop(composed, provider, monkeypatch):
    path, hooks = render(composed, provider)
    stops = commands(hooks, "Stop")
    assert stops.count(CAPTURE) == stops.count(FEEDBACK) == 1
    assert commands(hooks, "PreToolUse").count(DENY) == 1
    assert DENY not in stops

    def status():
        result = bundles.check(composed)
        item, = [i for i in result.items if i["event"] == "Stop"]
        return item["configured"], result.exit_code

    assert status() == ("ok", 0)
    path.write_text(path.read_text().replace(FEEDBACK, "removed"))
    assert status() == ("missing", 1)
    monkeypatch.setitem(bundles.SUPPORTED_EVENTS, provider,
                        bundles.SUPPORTED_EVENTS[provider] - {"Stop"})
    _, hooks = render(composed, provider)
    assert status() == ("unsupported", 1)
    assert FEEDBACK not in commands(hooks, "Stop")
    assert commands(hooks, "Stop").count(CAPTURE) == 1


@pytest.mark.parametrize("provider", bundles.HARNESSES)
def test_overlapping_bundle_capture_once(composed, provider, monkeypatch):
    monkeypatch.delenv("SHANTY_STOP_CAPTURE")
    for name in ("primary", "second"):
        register(composed, name, dict(event="Stop", command=CAPTURE))
    stops = commands(render(composed, provider)[1], "Stop")
    assert stops.count(CAPTURE) == stops.count(FEEDBACK) == 1


def test_agy_denial_then_two_requests_and_replay(composed):
    path, _ = render(composed, "agy")
    calls = []

    def runner(command, payload, timeout, env):
        if command == DENY:
            return 2, "", "tool refused"
        if command in (CAPTURE, FEEDBACK):
            calls.append((command, payload["hook_event_name"], payload["stop_hook_active"]))
            return 0, json.dumps(dict(decision="block", reason=command)), ""
        return 0, "", ""

    native = dict(conversationId="session")
    tool = dict(name="run_command", args={"CommandLine": "example"})
    assert agy_hooks.dispatch("PreToolUse", dict(native, toolCall=tool), path, runner=runner) == {
        "decision": "deny", "reason": "tool refused"}
    assert not calls
    idle = dict(native, fullyIdle=True, terminationReason="NO_TOOL_CALL")
    assert agy_hooks.dispatch("Stop", idle, path, runner=runner) == {
        "decision": "continue", "reason": f"{CAPTURE}\n{FEEDBACK}"}
    assert agy_hooks.dispatch("Stop", idle, path, runner=runner) == {}
    assert calls == [(cmd, "Stop", active) for active in (False, True)
                     for cmd in (CAPTURE, FEEDBACK)]


@pytest.mark.parametrize("provider", ["claude", "codex"])
def test_native_stop_contract_with_guarded_commands(composed, provider):
    # Native harnesses own dispatch. Model independent, order-insensitive
    # responders over the actual emitted groups, including the active replay.
    _, hooks = render(composed, provider)
    seen = []
    requests = []

    def respond(command, event, active=False):
        if command == DENY:
            return {"decision": "block", "reason": "tool refused"}
        if command in (CAPTURE, FEEDBACK):
            seen.append((event, command, active))
            if not active:
                return {"decision": "block", "reason": command}
        return {}

    assert {"decision": "block", "reason": "tool refused"} in [
        respond(cmd, "PreToolUse") for cmd in commands(hooks, "PreToolUse")]
    assert not seen
    for active in (False, True):
        for cmd in commands(hooks, "Stop"):
            reply = respond(cmd, "Stop", active)
            if reply:
                requests.append(reply["reason"])
    assert sorted(requests) == [CAPTURE, FEEDBACK]
    assert sorted(seen) == [("Stop", cmd, active) for cmd in (CAPTURE, FEEDBACK)
                            for active in (False, True)]


@pytest.mark.skipif(shutil.which("node") is None, reason="OpenCode bridge needs Node")
def test_opencode_denial_then_two_requests_and_nested_idle(composed):
    _, hooks = render(composed, "opencode")
    (composed / "bridge.mjs").write_text(opencode_bridge.SOURCE)
    # Replace spawn before loading the plugin so even built-in hooks stay inert.
    (composed / "runner.mjs").write_text(r"""
import child from "node:child_process";
import {syncBuiltinESMExports} from "node:module";
import {EventEmitter} from "node:events";
import assert from "node:assert/strict";
import {readFileSync} from "node:fs";
const hooks = JSON.parse(readFileSync(0, "utf8"));
const calls = [], prompts = [];
child.spawn = (_, args) => {
  const cmd = args.at(-1);
  const proc = new EventEmitter();
  proc.stdout = new EventEmitter();
  proc.stderr = new EventEmitter();
  proc.stdin = new EventEmitter();
  proc.stdin.end = input => {
    const payload = JSON.parse(input);
    if (cmd === "fixture-capture" || cmd === "fixture-feedback") {
      calls.push([cmd, payload.hook_event_name, payload.stop_hook_active]);
      proc.stdout.emit("data", Buffer.from(JSON.stringify({decision:"block", reason:cmd})));
    }
    if (cmd === "fixture-deny") {
      proc.stderr.emit("data", "tool refused");
      proc.emit("close", 2);
    } else proc.emit("close", 0);
  };
  return proc;
};
syncBuiltinESMExports();
const plugin = (await import("./bridge.mjs")).default;
const sessionID = "session";
const idle = () => bridge.event({event:{type:"session.idle",properties:{sessionID}}});
const client = {session:{prompt:async ({body}) => {
  prompts.push(body.parts[0].text);
  if (prompts.length === 1) await idle();
}}};
const bridge = await plugin({client,directory:process.cwd()}, {hooks});
await idle();
await bridge["chat.message"]({sessionID, model:{providerID:"test",modelID:"model"}}, {parts:[]});
await assert.rejects(bridge["tool.execute.before"]({sessionID,tool:"bash"}, {args:{}}), /tool refused/);
assert.deepEqual(calls, []);
await idle();
console.log(JSON.stringify({calls,prompts}));
""")
    run = subprocess.run(["node", "runner.mjs"], cwd=composed, input=json.dumps(hooks),
                         text=True, capture_output=True, timeout=15, check=True)
    assert json.loads(run.stdout) == {
        "prompts": [f"{CAPTURE}\n{FEEDBACK}"],
        "calls": [[cmd, "Stop", active] for active in (False, True)
                  for cmd in (CAPTURE, FEEDBACK)],
    }
