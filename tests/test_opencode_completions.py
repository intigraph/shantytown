"""Offline delivery contract for OpenCode. The fake receiver never repairs IDs."""

import json
import shlex
import shutil
import sqlite3
import subprocess
import sys
from contextlib import closing
from pathlib import Path

import pytest

from shantytown import stats
from shantytown.opencode_bridge import SOURCE

RUNNER = """
import plugin from './bridge.mjs';
import {readFileSync} from 'node:fs';

const {hooks, steps} = JSON.parse(readFileSync('scenario.json'));
const bridge = await plugin({directory:process.cwd(), client:{}}, {hooks});
for (const [event, callID] of steps) {
  const args = {command:'echo synthetic'};
  const input = {sessionID:'offline', tool:'bash', callID, args};
  if (event === 'pre') {
    await bridge['tool.execute.before'](input, {args});
  } else {
    let output;
    try { output = syntheticTool(event); }
    catch { continue; }
    await bridge['tool.execute.after'](input, output);
  }
}
function syntheticTool(event) {
  if (event === 'throw') throw new Error('synthetic tool error');
  return event === 'error' ? {error:'synthetic failure'} : {output:'ok'};
}
"""

# A hook exit alone cannot prove capture ran. Journal only after the real
# observer returns, and keep the receiver's effects separate from its replies.
HOOK = """
import json, sys
from pathlib import Path

mode = sys.argv[1]
payload = json.load(sys.stdin)
if mode == 'capture':
    sys.path.insert(0, sys.argv[2])
    from shantytown.stats import capture
    capture(Path.cwd(), payload)
with open(mode + '.jsonl', 'a') as stream:
    print(json.dumps(payload), file=stream)
if mode == 'dp' and Path('lose-ack').exists():
    Path('lose-ack').unlink()
    sys.exit(1)
print(json.dumps({'received': True}))
"""


def command(mode):
    return [sys.executable, "-I", "hook.py", mode, str(Path(__file__).resolve().parents[1])]


def journal(root, mode):
    path = root / f"{mode}.jsonl"
    return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []


def call_id(payload):
    return payload.get("tool_use_id") or payload.get("tool_call_id")


def observations(root):
    with closing(sqlite3.connect(root / "stats.sqlite")) as db:
        events, = db.execute("SELECT count(*) FROM events WHERE kind='tool'").fetchone()
        outcomes = []
        if db.execute("SELECT 1 FROM sqlite_master WHERE name='tool_outcomes'").fetchone():
            outcomes = db.execute(
                "SELECT call_id, started IS NOT NULL, ended IS NOT NULL, state "
                "FROM tool_outcomes ORDER BY call_id"
            ).fetchall()
    return {
        "outcomes": outcomes,
        "events": events,
        "effects": [(call_id(p), p["tool_response"]) for p in journal(root, "dp")],
    }


def test_identified_payload_reaches_both_observers(tmp_path):
    (tmp_path / "hook.py").write_text(HOOK)
    payload = dict(session_id="offline", tool_name="Bash", tool_use_id="a")
    stats.capture(tmp_path, dict(payload, hook_event_name="PreToolUse"))
    payload.update(hook_event_name="PostToolUse", tool_response={"output": "ok"})
    stats.capture(tmp_path, payload)
    subprocess.run(["python3", "-I", "hook.py", "dp"], cwd=tmp_path,
                   input=json.dumps(payload), text=True, check=True, timeout=10)
    assert observations(tmp_path) == {
        "outcomes": [("a", True, True, "success")],
        "events": 1,
        "effects": [("a", {"output": "ok"})],
    }


SUCCESS = ("a", True, True, "success")
FAILED = ("a", True, True, "failed")
OPEN = ("a", True, False, "open")
UNPAIRED = ("a", False, True, "success")
OK = ("a", {"output": "ok"})
ERROR = ("a", {"error": "synthetic failure"})


@pytest.mark.skipif(shutil.which("node") is None, reason="OpenCode bridge requires Node")
@pytest.mark.parametrize("steps, outcomes, effects, lose_ack", [
    pytest.param("pre:a pre:b error:b ok:a", [SUCCESS, ("b", True, True, "failed")],
                 [("b", ERROR[1]), OK], False, id="distinct-identical-args"),
    pytest.param("pre:a ok:a ok:a", [SUCCESS], [OK], False, id="duplicate-end"),
    pytest.param("pre:a error:a ok:a", [FAILED], [ERROR], False, id="first-end-wins"),
    pytest.param("pre:a ok:a ok:a", [SUCCESS], [OK], True, id="replay-after-lost-ack"),
    pytest.param("ok:a pre:a", [UNPAIRED], [OK], False, id="late-start"),
    pytest.param("ok:a", [UNPAIRED], [OK], False, id="lost-start"),
    pytest.param("pre:a", [OPEN], [], False, id="lost-end"),
    pytest.param("pre:a throw:a", [OPEN], [], False, id="throw-without-after"),
])
def test_bridge_completion(tmp_path, steps, outcomes, effects, lose_ack):
    (tmp_path / "bridge.mjs").write_text(SOURCE)
    (tmp_path / "runner.mjs").write_text(RUNNER)
    (tmp_path / "hook.py").write_text(HOOK)
    if lose_ack:
        (tmp_path / "lose-ack").touch()
    capture = {"type": "command", "command": shlex.join(command("capture"))}
    dp = {"type": "command", "command": shlex.join(command("dp"))}
    hooks = {"PreToolUse": [{"hooks": [capture]}],
             "PostToolUse": [{"hooks": [capture, dp]}],
             "PostToolUseFailure": [{"hooks": [capture, dp]}]}
    sequence = [step.split(":") for step in steps.split()]
    (tmp_path / "scenario.json").write_text(json.dumps({"hooks": hooks, "steps": sequence}))
    subprocess.run(["node", "runner.mjs"], cwd=tmp_path, check=True, timeout=30,
                   env={"HOME": str(tmp_path), "PATH": "/usr/bin:/bin"})
    assert not (tmp_path / "lose-ack").exists()
    captured = journal(tmp_path, "capture")
    assert captured
    assert all(p["session_id"] == "offline" and p["tool_name"] == "Bash" for p in captured)
    # The bridge may suppress replays before either observer sees them.
    assert {**observations(tmp_path), "ids": {call_id(p) for p in captured}} == {
        "ids": {call for _, call in sequence},
        "outcomes": outcomes,
        "events": len(effects),
        "effects": effects,
    }


@pytest.mark.skipif(shutil.which("node") is None, reason="OpenCode bridge requires Node")
def test_concurrent_completion_claim_requires_both_ids(tmp_path):
    (tmp_path / "bridge.mjs").write_text(SOURCE)
    (tmp_path / "hook.py").write_text(HOOK)
    dp = {"type": "command", "command": shlex.join(command("dp"))}
    (tmp_path / "hooks.json").write_text(json.dumps({"PostToolUse": [{"hooks": [dp]}]}))
    (tmp_path / "runner.mjs").write_text("""
import plugin from './bridge.mjs';
import {readFileSync} from 'node:fs';
const hooks = JSON.parse(readFileSync('hooks.json'));
const bridge = await plugin({directory:process.cwd(), client:{}}, {hooks});
for (const [sessionID, callID] of [['one','a'], ['two','a'], ['one',null], ['', 'b']]) {
  const finish = () => bridge['tool.execute.after']({sessionID, callID, tool:'bash'}, {output:'ok'});
  await Promise.all([finish(), finish()]);
}
""")
    subprocess.run(["node", "runner.mjs"], cwd=tmp_path, check=True, timeout=30,
                   env={"HOME": str(tmp_path), "PATH": "/usr/bin:/bin"})
    assert [(p["session_id"], call_id(p)) for p in journal(tmp_path, "dp")] == [
        ("one", "a"), ("two", "a"), ("one", None), ("one", None), ("", "b"), ("", "b"),
    ]
