"""Exercise the native prompt paths with offline retrieval output."""
import json
import shutil
import subprocess

import pytest

from shantytown.agy_hooks import dispatch
from shantytown.opencode_bridge import SOURCE


NOTE = """Bobbin found 3 relevant files (4 direct, 0 coupled, 0 bridged, 4/60 budget lines, 0 held back) [injection_id: inj-example]:

=== Source Files ===

--- src/example.py:10-12 (function, score 0.98) ---
""" + "    print('example')\n" * 280


def settings(tmp_path):
    (tmp_path / "retrieve.py").write_text(f"""import json, sys
p = json.load(sys.stdin)
note = {NOTE!r}
print('private diagnostic', file=sys.stderr)
prompt = p.get('prompt')
if prompt == 'oversize':
    print(note + 'é' * 33000)
elif prompt == 'crlf':
    sys.stdout.buffer.write(note.encode() + b'x\\r\\n' * 22000)
elif prompt == 'literal':
    print(note + '�')
elif prompt == 'invalid':
    sys.stdout.buffer.write(note.encode() + bytes([255]))
elif prompt == 'broken':
    print('  {{"hookSpecificOutput":' + note)
elif prompt == 'diagnostic':
    print('warning: missing index [injection_id: inj-example]')
elif prompt == 'block':
    print(json.dumps(dict(decision='block', reason='blocked')))
elif prompt == 'json':
    print(json.dumps(dict(hookSpecificOutput=dict(additionalContext='structured'))))
else:
    print(note)
    if prompt == 'error': sys.exit(1)
    if prompt == 'refuse': sys.exit(2)
""")
    hook = {"type": "command", "command": "python3 retrieve.py"}
    stop = {"type": "command", "command": """echo '{"decision":"block","reason":"finish"}'"""}
    groups = [{"hooks": [hook]}]
    path = tmp_path / "settings.json"
    path.write_text(json.dumps({"hooks": {
        "UserPromptSubmit": [{"hooks": [hook, {"type": "command", "command": "echo unrelated"}]}],
        "PostToolUse": groups, "Stop": [{"hooks": [hook, stop]}],
    }}))
    return path


def test_agy_plain_prompt(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    path = settings(tmp_path)

    def invoke(prompt, number=0):
        native = dict(conversationId="a", invocationNum=number, lastUserInput=prompt)
        result = dispatch("PreInvocation", native, path)
        return [step["systemMessage"]["systemMessage"] for step in result.get("injectSteps", [])]

    assert invoke("search") == [NOTE.strip()]
    assert invoke("literal") == [NOTE + "�"]
    assert invoke("search", 1) == []
    for prompt in ("oversize", "crlf", "broken", "diagnostic", "error", ""):
        assert invoke(prompt) == []
    assert invoke("json") == ["structured"]
    assert invoke("block") == ["blocked"]
    assert invoke("refuse") == ["st hook requests continuation"]
    assert dispatch("Stop", dict(conversationId="a", fullyIdle=True,
                                 terminationReason="NO_TOOL_CALL"), path) == {
        "decision": "continue", "reason": "finish",
    }


@pytest.mark.skipif(shutil.which("node") is None, reason="requires Node")
def test_opencode_plain_prompt(tmp_path):
    settings(tmp_path)
    (tmp_path / "bridge.mjs").write_text(SOURCE)
    (tmp_path / "note.txt").write_text(NOTE.strip())
    (tmp_path / "runner.mjs").write_text("""
import assert from 'node:assert/strict';
import {readFileSync} from 'node:fs';
import plugin from './bridge.mjs';
const calls = [];
const client = {session:{prompt:async request => calls.push(request.body.parts)}};
const h = await plugin({client,directory:process.cwd()}, JSON.parse(readFileSync('settings.json')));
const send = (text,sessionID='a') => h['chat.message']({sessionID,model:{providerID:'local',modelID:'test'}},{parts:[{type:'text',text}]});
async function notes(sessionID='a') {
  const out = {system:[]};
  await h['experimental.chat.system.transform']({sessionID},out);
  return out.system;
}
await send('search');
assert.deepEqual(await notes('b'), []);
assert.deepEqual(await notes(), [readFileSync('note.txt','utf8')]);
assert.deepEqual(await notes(), []);
await send('literal');
assert.deepEqual(await notes(), [readFileSync('note.txt','utf8') + '\\n�']);
await send('search');
await send('json');
assert.deepEqual(await notes(), ['structured']);
for (const text of ['oversize','crlf','invalid','broken','diagnostic','error','']) {
  await send(text);
  assert.deepEqual(await notes(), []);
}
await send('search');
await assert.rejects(send('block'), /blocked/);
await assert.rejects(send('refuse'), /prompt refused/);
assert.deepEqual(await notes(), []);
await send('search');
await h['tool.execute.after']({sessionID:'a',tool:'read',args:{}},{});
await h.event({event:{type:'session.idle',properties:{sessionID:'a'}}});
assert.deepEqual(calls, [[{type:'text',text:'finish'}]]);
assert.deepEqual(await notes(), []);
""")
    subprocess.run(["node", "runner.mjs"], cwd=tmp_path, check=True, timeout=30)


@pytest.mark.skipif(shutil.which("node") is None, reason="requires Node")
def test_opencode_oversized_refusals(tmp_path):
    settings(tmp_path)
    (tmp_path / "bridge.mjs").write_text(SOURCE)
    (tmp_path / "overflow.py").write_text("""
import time
print('{"decision":"block","reason":"finish"}', flush=True)
time.sleep(0.05)
print(' ' * 1048577)
""")
    (tmp_path / "runner.mjs").write_text("""
import assert from 'node:assert/strict';
import plugin from './bridge.mjs';
const calls = [];
const client = {session:{prompt:async request => calls.push(request.body.parts)}};
const overflow = {type:'command',command:'python3 overflow.py'};
const hooks = {Stop:[{hooks:[overflow]}], PreToolUse:[{hooks:[overflow]}],
               UserPromptSubmit:[{hooks:[{type:'command',command:'python3 retrieve.py'},overflow]}]};
const h = await plugin({client,directory:process.cwd()}, {hooks});
const sessionID = 'a';
const send = () => h['chat.message']({sessionID,model:{providerID:'local',modelID:'test'}},
                        {parts:[{type:'text',text:'search'}]});
await assert.rejects(send(), /UserPromptSubmit hook output exceeded 1 MiB/);
const out = {system:[]};
await h['experimental.chat.system.transform']({sessionID},out);
assert.deepEqual(out.system, []);
await assert.rejects(h['tool.execute.before']({sessionID,tool:'read'},{args:{}}),
                     /PreToolUse hook output exceeded 1 MiB/);
hooks.UserPromptSubmit = [];
await send();
await h.event({event:{type:'session.idle',properties:{sessionID}}});
assert.deepEqual(calls, [[{type:'text',text:'Stop hook output exceeded 1 MiB'}]]);
""")
    subprocess.run(["node", "runner.mjs"], cwd=tmp_path, check=True, timeout=30)
