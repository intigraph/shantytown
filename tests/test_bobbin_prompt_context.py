"""Exercise prompt output boundaries without starting a native harness."""

import json
import shlex
import shutil
import subprocess
import sys
import tomllib

import pytest

from shantytown import agy, harness, hook_bundles, opencode, opencode_bridge

EVENT = "UserPromptSubmit"
MARKER = "Bobbin found 1 relevant file [injection_id: inj-fixture-only]"
TURNS = [("alpha", "find references"), ("beta", "find references"), ("alpha", "next question")]


def projected(root, name):
    script = root / "fixture.py"
    (root / "note").write_text(MARKER)
    script.write_text('''import json, sys
from pathlib import Path

payload = json.load(sys.stdin)
turn = [payload["session_id"], payload["prompt"]]
with Path(__file__).with_name("calls").open("a") as log:
    print(json.dumps([payload["hook_event_name"], *turn]), file=log)
if turn == ["alpha", "find references"]:
    print(json.dumps({"hookSpecificOutput": {
        "hookEventName": "UserPromptSubmit", "additionalContext": Path(__file__).with_name("note").read_text()}}))
else:
    print("{}")
''')
    command = shlex.join([sys.executable, str(script)])
    bundle = root / "bundle.json"
    bundle.write_text(json.dumps({
        "schema": hook_bundles.SCHEMA, "name": "prompt-example", "owner": "fixture",
        "version": "1.0.0", "roles": ["worker"],
        "hooks": [{"event": EVENT, "command": command, "harnesses": [name]}],
    }))
    hook_bundles.register(root, bundle)
    adapter = harness.get(name)
    text = adapter.render(adapter.settings("worker", root=root), root=root)
    if name == "opencode":
        data = opencode.bridge_options(text)
    else:
        data = tomllib.loads(text) if name == "codex" else json.loads(text)

    # Never execute the built-in observers alongside the fixture.
    groups = [g for g in data["hooks"][EVENT] if any(h["command"] == command for h in g["hooks"])]
    group, = groups
    hook, = group["hooks"]
    assert hook["type"] == "command" and not group.get("matcher")
    return {"hooks": {EVENT: groups}}


def check_calls(root):
    calls = (root / "calls").read_text().splitlines()
    assert [json.loads(line) for line in calls] == [[EVENT, *turn] for turn in TURNS]


def invoke(command, payload, root):
    result = subprocess.run(shlex.split(command), input=json.dumps(payload), cwd=root,
                            capture_output=True, text=True, check=True, timeout=10)
    return json.loads(result.stdout)


@pytest.mark.parametrize("name", ["claude", "codex"])
def test_projected_command_stdout_before_native_consumption(tmp_path, name):
    # These adapters delegate consumption of hook stdout to the native client.
    command = projected(tmp_path, name)["hooks"][EVENT][0]["hooks"][0]["command"]
    answers = [invoke(command, {"hook_event_name": EVENT, "session_id": session,
                                "prompt": prompt}, tmp_path) for session, prompt in TURNS]
    check_calls(tmp_path)
    assert answers == [{"hookSpecificOutput": {
        "hookEventName": EVENT, "additionalContext": MARKER}}, {}, {}]


def test_agy_preinvocation_consumes_only_fresh_prompt_context(tmp_path):
    settings = tmp_path / "settings.json"
    settings.write_text(json.dumps(projected(tmp_path, "agy")))
    command = agy.projected_hooks(settings)["PreInvocation"][0]["command"]

    def submit(turn, number=0):
        session, prompt = turn
        return invoke(command, {"conversationId": session, "lastUserInput": prompt,
                                "invocationNum": number}, tmp_path)

    assert submit(TURNS[0]) == {"injectSteps": [{"systemMessage": {"systemMessage": MARKER}}]}
    assert submit(TURNS[0], 1) == {}
    for turn in TURNS[1:]:
        assert submit(turn) == {"injectSteps": []}
    check_calls(tmp_path)


@pytest.fixture
def opencode_systems(tmp_path):
    if not shutil.which("node"):
        pytest.skip("OpenCode bridge requires Node")
    options = projected(tmp_path, "opencode")
    (tmp_path / "bridge.mjs").write_text(opencode_bridge.SOURCE)
    (tmp_path / "runner.mjs").write_text("""
import plugin from './bridge.mjs';
import {readFileSync} from 'node:fs';
const {options, turns} = JSON.parse(readFileSync(0));
const hooks = await plugin({client: {}, directory: process.cwd()}, options);
const systems = [];
for (const [sessionID, text] of turns) {
    await hooks['chat.message']({sessionID}, {parts: [{type: 'text', text}]});
    const output = {system: ['baseline']};
    await hooks['experimental.chat.system.transform']({sessionID}, output);
    systems.push(output.system);
}
console.log(JSON.stringify(systems));
""")
    systems = invoke("node runner.mjs", {"options": options, "turns": TURNS}, tmp_path)
    check_calls(tmp_path)
    return systems


def test_opencode_consumes_context_only_in_originating_session(opencode_systems):
    first, unrelated, _ = opencode_systems
    assert first == ["baseline", MARKER]
    assert unrelated == ["baseline"]


class StalePromptContext(AssertionError):
    pass


@pytest.mark.xfail(strict=True, raises=StalePromptContext,
                   reason="OpenCode retains earlier prompt notes in the session context map")
def test_opencode_next_prompt_excludes_stale_context(opencode_systems):
    if opencode_systems[2] == ["baseline", MARKER]:
        raise StalePromptContext(opencode_systems[2])
    assert opencode_systems[2] == ["baseline"]
