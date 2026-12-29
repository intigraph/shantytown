"""Exercise rendered worker hooks with local receipts, without starting providers."""
import json
import re
import shlex
import sys
import tomllib

import pytest

from shantytown import agy, agy_hooks, codex, harness, runtime
from shantytown.protocols import Agent


@pytest.fixture(params=["claude", "codex", "agy"])
def worker(request, tmp_path, monkeypatch):
    program = harness.get(request.param)
    receipt = tmp_path / "calls"
    guard = tmp_path / "yupana"
    guard.write_text(f"#!{sys.executable}\n" + """
import json, os, sys
event = json.load(sys.stdin)
with open("calls", "a") as out:
    print(json.dumps([sys.argv[1:], os.environ["BOBBIN_ROLE"], event]), file=out)
args = event["tool_input"]
target = args.get("file_path", args.get("target", ""))
if target.endswith(("protected", "crash")):
    print(json.dumps({"hookSpecificOutput": {"hookEventName": "PreToolUse",
        "permissionDecision": "deny", "permissionDecisionReason": target}}))
if target.endswith("crash"):
    sys.exit(2)
""")
    guard.chmod(0o700)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("SHANTY_MCP_GUARD", "yupana mcp")
    card = Agent("fixture", role="worker", harness=request.param, workspace=str(tmp_path))
    launch = program.launch(card, str(tmp_path / program.settings_name("worker")), root=tmp_path)
    [tenant] = [word.split("=", 1)[1] for word in shlex.split(launch)
                if word.startswith("BOBBIN_ROLE=")]
    assert tenant == "worker"
    settings = program.render(program.settings("worker", tmp_path), root=tmp_path)
    if request.param == "codex":
        settings = codex.with_workspace_hooks(settings, "worker", tmp_path)
        data = tomllib.loads(codex.with_workspace_hooks(settings, "worker", tmp_path))
    else:
        data = json.loads(settings)
        assert data["env"]["BOBBIN_ROLE"] == "worker"
    if request.param == "agy":
        config = tmp_path / "settings.json"
        config.write_text(settings)
        (tmp_path / ".agents").mkdir()
        agy.project_hooks(tmp_path, config)
        native = json.loads((tmp_path / ".agents/hooks.json").read_text())
        assert native["shantytown"]["PreToolUse"] == agy.projected_hooks(config)["PreToolUse"]
        (tmp_path / ".agents/mcp_config.json").write_text('{"mcpServers":{"fixture":{}}}')

    def run(command, payload, timeout, env):
        # Never run telemetry or workspace side effects in a policy fixture.
        if command not in (runtime.pre_edit_guard_command(), "yupana mcp") and (
                "shantytown.codex_pre_edit" not in command):
            return 0, "", ""
        return agy_hooks.execute(command, payload, timeout, {
            "PATH": str(tmp_path), "HOME": str(tmp_path), "BOBBIN_ROLE": env["BOBBIN_ROLE"]})

    def invoke(kind, target):
        path = str(tmp_path / target)
        if request.param == "agy":
            call = ({"name": "write_file", "args": {"Path": path, "Content": "x"}}
                    if kind == "edit" else {"name": "call_mcp_tool", "args": {
                        "ServerName": "fixture", "ToolName": "check", "Arguments": {"target": target}}})
            monkeypatch.setenv("BOBBIN_ROLE", tenant)
            return agy_hooks.dispatch("PreToolUse", {"toolCall": call,
                "workspacePaths": [str(tmp_path)]}, config, runner=run)
        if kind == "mcp":
            tool, args = "mcp__fixture__check", {"target": target}
        elif kind == "patch":
            tool, args = "apply_patch", {"command": target}
        elif request.param == "codex":
            tool = "apply_patch"
            args = {"command": f"*** Begin Patch\n*** Update File: {target}\n@@\n-x\n+y\n*** End Patch"}
        else:
            tool, args = "Edit", {"file_path": path}
        event = {"hook_event_name": "PreToolUse", "tool_name": tool,
                 "tool_input": args, "cwd": str(tmp_path)}
        outputs = []
        for group in data["hooks"]["PreToolUse"]:
            if re.search(group["matcher"], tool):
                for hook in group["hooks"]:
                    code, out, err = run(hook["command"], event, 30, {"BOBBIN_ROLE": tenant})
                    assert code == 0, err
                    if out:
                        outputs.append(json.loads(out)["hookSpecificOutput"])
        assert len(outputs) <= 1
        return outputs[0] if outputs else {}

    return invoke, receipt, request.param


@pytest.mark.parametrize("kind", ["edit", "mcp"])
@pytest.mark.parametrize("target", ["safe", "protected"])
def test_worker_policy_receipt(worker, tmp_path, kind, target):
    invoke, receipt, provider = worker
    answer = invoke(kind, target)
    [(argv, tenant, event)] = [json.loads(line) for line in receipt.read_text().splitlines()]
    assert tenant == "worker"
    if kind == "edit":
        assert argv == ["hook", "pre-edit"]
        assert event["tool_input"]["file_path"] == str(tmp_path / target)
    else:
        assert argv == ["mcp"]
        assert event["tool_name"] == "mcp__fixture__check"
        assert event["tool_input"] == {"target": target}
    if target == "protected":
        assert answer.get("decision", answer.get("permissionDecision")) == "deny"
        assert answer.get("reason", answer.get("permissionDecisionReason")).endswith(target)
    else:
        assert answer == ({"decision": "allow"} if provider == "agy" else {})


def test_failed_edit_guard_cannot_leak_partial_denial(worker):
    invoke, receipt, provider = worker
    assert invoke("edit", "crash") == ({"decision": "allow"} if provider == "agy" else {})
    assert len(receipt.read_text().splitlines()) == 1


@pytest.mark.parametrize("provider", ["claude", "codex", "agy"])
def test_unconfigured_mcp_guard_stays_absent(tmp_path, provider):
    groups = harness.get(provider).settings("worker", tmp_path)["hooks"]["PreToolUse"]
    assert not any(g.get("matcher") == "mcp__.*" for g in groups)


@pytest.mark.parametrize("worker", ["codex"], indirect=True)
def test_later_move_denial_survives_earlier_guard_failure(worker, tmp_path):
    invoke, receipt, _ = worker
    answer = invoke("patch", """*** Begin Patch
*** Add File: safe
+x
*** Delete File: crash
*** Update File: old
*** Move to: protected
@@
-x
+y
*** End Patch""")
    assert answer["permissionDecision"] == "deny"
    assert answer["permissionDecisionReason"] == str(tmp_path / "protected")
    calls = [json.loads(line)[2] for line in receipt.read_text().splitlines()]
    assert [e["tool_name"] for e in calls] == ["Write", "Edit", "Edit", "Edit"]
    assert [e["tool_input"]["file_path"] for e in calls] == [
        str(tmp_path / name) for name in ("safe", "crash", "old", "protected")]


@pytest.mark.parametrize("worker", ["codex"], indirect=True)
def test_patch_body_cannot_fabricate_a_target(worker):
    invoke, receipt, _ = worker
    assert invoke("patch", "*** Begin Patch\n+*** Add File: protected\n*** End Patch") == {}
    assert not receipt.exists()
