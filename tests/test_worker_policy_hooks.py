"""Exercise rendered worker hooks with local receipts, without starting providers."""
import io
import json
import re
import shlex
import sys
import tomllib

import pytest

from shantytown import agy, agy_hooks, codex, codex_pre_edit, harness, runtime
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
target = args.get("file_path", args.get("target", args.get("label", "")))
if target.endswith("slow"):
    import time
    time.sleep(10)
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
        # Replay the exact matcher that fired in Codex CLI 0.177.3.
        # Sample values exercise both outcomes for each observed input shape.
        observed = None
        if request.param == "codex":
            if kind == "mcp":
                observed = "mcp__.*"
                tool, args = "mcp__fixture__ping", {"label": target}
            else:
                observed = "^apply_patch$"
                patch = (target if kind == "patch" else
                         f"*** Begin Patch\n*** Update File: {target}\n@@\n-x\n+y\n*** End Patch")
                tool, args = "apply_patch", {"command": patch}
        elif kind == "mcp":
            tool, args = "mcp__fixture__check", {"target": target}
        else:
            tool, args = "Edit", {"file_path": path}
        event = {"hook_event_name": "PreToolUse", "tool_name": tool,
                 "tool_input": args, "cwd": str(tmp_path)}
        outputs = []
        for group in data["hooks"]["PreToolUse"]:
            if observed is not None and group["matcher"] != observed:
                continue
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
        if provider == "codex":
            assert event["tool_name"] == "mcp__fixture__ping"
            assert event["tool_input"] == {"label": target}
        else:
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


@pytest.mark.parametrize("worker", ["codex"], indirect=True)
def test_slow_source_guard_leaves_time_for_move_destination(worker, tmp_path, monkeypatch, capsys):
    _, receipt, _ = worker
    monkeypatch.setenv("PATH", str(tmp_path))
    monkeypatch.setenv("BOBBIN_ROLE", "worker")
    monkeypatch.setattr(codex_pre_edit, "PRE_EDIT_TOTAL_BUDGET_SECS", 2)
    patch = """*** Begin Patch
*** Update File: slow
*** Move to: protected
@@
-x
+y
*** End Patch"""
    event = {"hook_event_name": "PreToolUse", "tool_name": "apply_patch",
             "tool_input": {"command": patch}, "cwd": str(tmp_path)}
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(event)))
    codex_pre_edit.main()
    calls = [json.loads(line)[2] for line in receipt.read_text().splitlines()]
    assert [e["tool_input"]["file_path"] for e in calls] == [
        str(tmp_path / "slow"), str(tmp_path / "protected")]
    answer = json.loads(capsys.readouterr().out)["hookSpecificOutput"]
    assert answer["permissionDecision"] == "deny"
    assert answer["permissionDecisionReason"] == str(tmp_path / "protected")


@pytest.mark.parametrize("worker", ["codex"], indirect=True)
@pytest.mark.parametrize("newline", ["\n", "\r\n"])
def test_added_text_cannot_fabricate_a_delete(worker, tmp_path, newline):
    invoke, receipt, _ = worker
    patch = newline.join([
        "*** Begin Patch",
        "*** Add File: safe",
        "+text\u2028*** Delete File: protected",
        "+text\f*** Delete File: protected",
        "*** End Patch",
    ])
    assert invoke("patch", patch) == {}
    [event] = [json.loads(line)[2] for line in receipt.read_text().splitlines()]
    assert event["tool_name"] == "Write"
    assert event["tool_input"]["file_path"] == str(tmp_path / "safe")


def test_patch_preserves_separators_inside_filename(tmp_path):
    name = "one\u2028two\fthree"
    patch = f"*** Begin Patch\r\n*** Delete File: {name}\r\n*** End Patch"
    [edit] = codex_pre_edit.targets({"tool_name": "apply_patch", "cwd": str(tmp_path),
                                    "tool_input": {"command": patch}})
    assert edit["tool_input"]["file_path"] == str(tmp_path / name)


def test_move_guard_uses_only_remaining_patch_budget(monkeypatch, tmp_path):
    from subprocess import CompletedProcess, TimeoutExpired
    from types import SimpleNamespace

    patch = "*** Begin Patch\n*** Update File: slow\n*** Move to: protected\n@@\n-x\n+y\n*** End Patch"
    event = {"tool_name": "apply_patch", "cwd": str(tmp_path), "tool_input": {"command": patch}}
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(event)))
    monkeypatch.setattr(codex_pre_edit, "PRE_EDIT_TOTAL_BUDGET_SECS", 2)
    now = 10.0
    calls = []

    def run(cmd, *, input, timeout, **kwargs):
        nonlocal now
        calls.append((json.loads(input)["tool_input"]["file_path"], timeout))
        if len(calls) == 1:
            # Include cleanup time so a fixed per-file timeout also fails.
            now += timeout + 0.25
            raise TimeoutExpired(cmd, timeout)
        return CompletedProcess(cmd, 0, stdout="")

    monkeypatch.setattr(codex_pre_edit, "time", SimpleNamespace(monotonic=lambda: now))
    monkeypatch.setattr(codex_pre_edit.subprocess, "run", run)
    codex_pre_edit.main()
    assert calls == [(str(tmp_path / "slow"), 1.0), (str(tmp_path / "protected"), 0.75)]
