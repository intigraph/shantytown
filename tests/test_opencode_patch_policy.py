"""Synthetic bridge calls cannot qualify OpenCode's native patch mapping."""

import json
import shutil
import subprocess

import pytest

from shantytown.opencode_bridge import SOURCE


@pytest.mark.skipif(shutil.which("node") is None, reason="bridge tests require Node")
@pytest.mark.parametrize(
    ("body", "extra"),
    [
        pytest.param("*** Add File: new.txt\n+hello", {}, id="single-add"),
        pytest.param(
            "*** Update File: first.txt\n@@\n-old\n+new\n"
            "*** Add File: second.txt\n+hello\n"
            "*** Delete File: third.txt",
            {},
            id="multiple-targets",
        ),
        pytest.param(
            "*** Update File: old.txt\n*** Move to: new.txt\n@@\n-old\n+new",
            {},
            id="move",
        ),
        pytest.param(
            "*** Delete File: actual.txt",
            {"filePath": "other.txt"},
            id="conflicting-path-hint",
        ),
        pytest.param(
            "*** Add File: dir/../same.txt\n+one\n*** Delete File: same.txt",
            {},
            id="aliased-targets",
        ),
        pytest.param("*** Update File: \n@@\n-old\n+new", {}, id="empty-target"),
    ],
)
def test_apply_patch_refused_before_policy_dispatch(tmp_path, body, extra):
    args = {"patchText": f"*** Begin Patch\n{body}\n*** End Patch\n", **extra}
    (tmp_path / "bridge.mjs").write_text(SOURCE)
    (tmp_path / "runner.mjs").write_text("""
import assert from 'node:assert/strict';
import {existsSync, readFileSync} from 'node:fs';
import plugin from './bridge.mjs';

const args = JSON.parse(readFileSync(0, 'utf8'));
const hooks = {PreToolUse: [{hooks: [{type: 'command', command: 'cat > dispatched'}]}]};
const bridge = await plugin({client: {}, directory: process.cwd()}, {hooks});
const before = (tool, args) => bridge['tool.execute.before']({sessionID: 'test', tool}, {args});

await assert.rejects(before('apply_patch', args), /apply_patch mapping is unmeasured; tool refused/);
assert.equal(existsSync('dispatched'), false);

// A mapped edit must reach the same permissive hook for silence to mean refusal.
await before('edit', {filePath: 'control.txt', oldString: 'old', newString: 'new'});
const payload = JSON.parse(readFileSync('dispatched', 'utf8'));
assert.equal(payload.tool_name, 'Edit');
assert.equal(payload.tool_input.file_path, 'control.txt');
""")
    subprocess.run(
        ["node", "runner.mjs"],
        cwd=tmp_path,
        input=json.dumps(args),
        text=True,
        check=True,
        timeout=15,
    )
