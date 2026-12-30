import hashlib
import json
from pathlib import Path
import sys
import time

import pytest

from shantytown import agy_headless, cli, config, ephemeral as eph, job_tools
from shantytown.tmux import NullPanes


FAKE = r'''
import json, os, shlex, subprocess, sys
from pathlib import Path

assert "--sandbox" in sys.argv and "--print=" in sys.argv
assert "SHANTY_AGENT" not in os.environ
assert "SHANTY_REMOTE_CONTROL" not in os.environ
assert not {"--remote-control", "--remote-agent", "remote-control"}.intersection(sys.argv)
message = json.load(sys.stdin)
assert message["event"] == "user"
assert message["message"]["content"].endswith(brief)
assert str(Path.cwd()) == workspace
if case == "signed-out":
    sys.exit("Sign in required")
hook = json.loads((Path.home()/".gemini/config/hooks.json").read_text())
command = hook["review"]["PreToolUse"][0]["hooks"][0]["command"]
args = dict(ServerName="facts", ToolName="quipu_search", Arguments={"query": "λ"})
call = dict(name="call_mcp_tool", args=args)
if case == "write":
    args["ToolName"] = "quipu_write"
if case == "outside":
    args["ToolName"] = "quipu_query"
if case == "shell":
    call["name"] = "run_command"
native = dict(workspacePaths=[workspace], toolCall=call)
answer = subprocess.check_output(shlex.split(command), input=json.dumps(native).encode())
assert json.loads(answer)["decision"] == ("deny" if case in ("write","outside","shell") else "allow")
print(json.dumps(dict(event="init",init=dict(model="other" if case=="model" else "test"))))
for _ in range(2 if case == "unguarded" else 1):
    print(json.dumps(dict(event="step_update", step_update=dict(step_type="tool"))))
if case == "bad-step":
    print(json.dumps(dict(event="step_update", step_update={})))
if case == "missing":
    sys.exit()
if case == "malformed":
    print("not JSON")
    sys.exit()
if case in target:
    target[case] = {"pr": 2, "head": "b"*40, "repo": "other/repo", "name": "eph-review-abcdef"}[case]
value = dict(target, verdict="request-changes", summary="修正\nline two")
if case == "verdict":
    value["verdict"] = "merged"
response = json.dumps(value)
if case == "duplicate-key":
    response = '{"verdict":"approve",' + response[1:]
result = dict(status="SUCCESS",response=response)
if case == "signed-out-result":
    result["finished_reason"] = "signed_out"
if case == "denied":
    result["denied_actions"] = ["write"]
if case == "invalid-response":
    result["response"] = "{} trailing data"
for _ in range(2 if case == "duplicate" else 1):
    print(json.dumps(dict(event="result",result=result)))
'''


@pytest.fixture
def review(tmp_path, monkeypatch):
    root = tmp_path / "store"
    workspace = tmp_path / "review"
    (workspace / ".agents").mkdir(parents=True)
    monkeypatch.chdir(workspace)
    profile = {"mcp_servers": ["facts"], "mcp_tools": {"facts": ["quipu_search"]},
               "verdicts": ["request-changes", "blocked"]}
    policy = config.Ephemeral(jobs=job_tools.validate_specs({"review": profile}, eph.JOBS))
    req = eph.Request(job="review", item="it-1", repo="org/repo", pr=1, head="a"*40, harness="agy")
    rec = eph.plan(req, root=root, policy=policy, actor="boss", administrator="boss",
                   host=None, now=time.time(), role_of=lambda _: "administrator")
    rec.update(workspace=str(workspace), state=eph.LIVE, model="test",
               item_context="Δ café\n  第二行\r\nthird line",
               jobspec=job_tools.bind(policy, "review", "agy"), kit_files_sha256={})
    for rel, data in [(".agents/hooks.json", {"shantytown": {}}),
                      (".agents/mcp_config.json", {"mcpServers": {"facts": {
                          "serverUrl": "https://example.invalid/mcp"}}})]:
        Path(rel).write_text(json.dumps(data))
        rec["kit_files_sha256"][rel] = hashlib.sha256(Path(rel).read_bytes()).hexdigest()
    eph.write(root, rec)
    monkeypatch.setenv("SHANTY_AGENT", rec["name"])
    monkeypatch.setattr(cli, "_panes", lambda _: NullPanes())
    monkeypatch.setattr(cli, "_spawn_actor", lambda **kw: rec["name"])
    monkeypatch.setattr(cli, "_spawn_write_verdict", lambda *a: ("", ""))
    monkeypatch.setattr(cli, "_spawn_request_changes", lambda *a, **kw: ([], ""))
    monkeypatch.setattr(cli, "_spawn_code_change_review", lambda *a: None)
    reports = []

    def end(a, name, verdict, summary, cause, **kwargs):
        reports.append((name, verdict, summary))
        return eph.record_result(a.root, name, verdict, summary, cause, time.time()), []

    monkeypatch.setattr(cli, "_spawn_end", end)
    brief = cli._spawn_job_prompt(rec)
    assert rec["item_context"] in brief

    def run(case="success"):
        binary = tmp_path / "agy"
        target = {key: rec[key] for key in ("name", "repo", "forge", "pr", "head")}
        binary.write_text(f"#!{sys.executable}\n{case=}\n{target=}\n{brief=}\nworkspace={str(workspace)!r}\n" + FAKE)
        binary.chmod(0o700)
        return agy_headless.run(root, rec["name"], binary=binary)

    return run, root, rec, reports


def test_one_accepted_report(review, monkeypatch):
    run, root, rec, reports = review
    monkeypatch.setenv("SHANTY_REMOTE_CONTROL", "true")
    (root / "shantytown.toml").write_text('[env]\nSHANTY_REMOTE_CONTROL = "true"\n')
    receipt = run()
    assert receipt == eph.read(root, rec["name"])["result"]
    assert receipt["verdict"] == "request-changes"
    assert receipt["summary"] == "修正\nline two"
    with pytest.raises(ValueError, match="live agy"):
        run()
    assert len(reports) == 1


@pytest.mark.parametrize("case", ["name", "repo", "pr", "head", "model", "write", "shell", "outside",
                                  "bad-step", "signed-out-result", "denied", "invalid-response",
                                  "unguarded", "duplicate", "duplicate-key", "missing", "malformed", "signed-out", "verdict"])
def test_no_report(review, case):
    run, root, rec, reports = review
    reason = "forbidden tool" if case in ("write", "shell", "outside") else None
    with pytest.raises(ValueError, match=reason):
        run(case)
    assert reports == [] and eph.read(root, rec["name"])["result"] is None


@pytest.mark.parametrize("case", ["spec", "hash", "workspace", "kit", "uid", "head"])
def test_binding_required(review, case):
    run, root, rec, reports = review
    if case == "spec":
        del rec["jobspec"]
    elif case == "hash":
        rec["jobspec"]["sha256"] = "0"*64
    elif case == "workspace":
        rec["workspace"] += "-other"
    elif case == "kit":
        Path(".agents/mcp_config.json").write_text("{}")
    elif case == "uid":
        rec["uid_binding"] = {"uid": 10000}
    else:
        rec["head"] = None
    eph.write(root, rec)
    with pytest.raises(ValueError):
        run()
    assert not reports


def test_zero_exit_without_receipt_is_unknown(review, monkeypatch):
    run, _, _, reports = review
    monkeypatch.setattr(cli, "main", lambda argv: reports.append(argv) or 0)
    with pytest.raises(ValueError, match="acceptance unproved"):
        run()
    assert len(reports) == 1


def test_report_refused_once(review, monkeypatch):
    run, root, rec, reports = review
    monkeypatch.setattr(cli, "main", lambda argv: reports.append(argv) or cli.REFUSED)
    with pytest.raises(ValueError, match="acceptance unproved"):
        run()
    assert len(reports) == 1 and eph.read(root, rec["name"])["result"] is None


def test_moved_binding_before_report(review, monkeypatch):
    run, root, rec, reports = review
    parse = agy_headless._terminal

    def moved(*args):
        result = parse(*args)
        rec["head"] = "b" * 40
        eph.write(root, rec)
        return result

    monkeypatch.setattr(agy_headless, "_terminal", moved)
    with pytest.raises(ValueError, match="binding changed"):
        run()
    assert not reports


PARSER = r'''
import os, sys
from pathlib import Path
if sys.argv[1:] == ["--version"]:
    print("1.6.3" if case == "old" else "1.6.4")
    sys.exit()
if sys.argv[-1] == "--st-unknown-isolation-control":
    assert not sys.stdin.read() and Path.home() == Path.cwd()
    assert "SHANTY_AGENT" not in os.environ
    if case == "ignored":
        sys.exit()
    unknown = [arg[1:] for arg in sys.argv[1:] if arg == case or arg.startswith("--st-unknown")]
    if case == "last":
        unknown = unknown[-1:]
    if case == "reverse":
        unknown.reverse()
    if case == "extra":
        unknown.append("-future")
    if case == "stdout":
        print("warning")
    print("flags provided but not defined:", *unknown, file=sys.stderr)
    if case != "missing-help":
        print("Usage of agy:\n  --sandbox  Enable sandbox", file=sys.stderr)
    if case == "drift" and "--sandbox" in sys.argv:
        print("extra diagnostic", file=sys.stderr)
    sys.exit(1 if case == "wrong-exit" else 2)
assert sys.argv.count("--disable-memory") == sys.argv.count("--no-server") == 1
'''


@pytest.fixture
def pane(review, tmp_path):
    from shantytown.harness import get
    from shantytown.protocols import Agent

    _, root, rec, _ = review
    card = Agent(rec["name"], **eph.card_for(rec, unattended=False))
    program = get("agy")
    settings = root / "settings" / program.settings_name(card.role)
    settings.parent.mkdir(parents=True)
    settings.write_text(program.render(program.settings(card.role, root)))
    settings = Path(job_tools.prepare_settings(root, card, str(settings)))
    binary = tmp_path / "agy"
    binary.write_text(f"#!{sys.executable}\ncase='success'\n" + PARSER)
    binary.chmod(0o700)
    return root, card, binary, settings


def test_isolated_pane_uses_private_state_and_durable_hooks(pane, monkeypatch):
    from shantytown import agy, agy_isolation, checkpoint_capture

    root, card, binary, settings = pane

    def capture(store, agent, item):
        assert (store, agent, item) == (root, card.name, "it-1")
        return {"SHANTY_CAPTURE_LEVEL": "fixture", "SHANTY_CAPTURE_DESTINATION": "spool"}

    monkeypatch.setattr(checkpoint_capture, "environment", capture)
    monkeypatch.setenv("AGY_SERVER", "shared")
    monkeypatch.setenv("XDG_CONFIG_HOME", "inherited")
    hooks = Path(card.workspace) / ".agents/hooks.json"
    before = hooks.read_bytes(), settings.read_bytes()
    assert b"shantytown.stats capture" in before[1]
    with agy_isolation.interactive(root, card, binary=binary) as (argv, cwd, env):
        assert argv == [str(binary), "--disable-memory", "--no-server", "--sandbox",
                        "--model", "test", "--settings", str(agy.native_settings_path(settings))]
        assert str(cwd) == card.workspace
        assert "AGY_SERVER" not in env and "XDG_CONFIG_HOME" not in env
        assert env["SHANTY_AGENT"] == card.name and env["SHANTY_CAPTURE_LEVEL"] == "fixture"
        assert env["SHANTY_AGY_RECEIPT"] == str(agy.receipt_path(root, card.name))
        home = Path(env["HOME"])
        assert home.stat().st_mode & 0o777 == 0o700
        for key in ("TMPDIR", "XDG_RUNTIME_DIR"):
            directory = Path(env[key])
            assert directory.parent == home and directory.stat().st_mode & 0o777 == 0o700
        (home / "memory").write_text("canary")
        with agy_isolation.interactive(root, card, binary=binary) as (_, _, other):
            assert home != Path(other["HOME"])
            assert not (Path(other["HOME"]) / "memory").exists()
    assert not home.exists()
    assert (hooks.read_bytes(), settings.read_bytes()) == before


@pytest.mark.parametrize("arg", ["--remote-agent", "--remote-control", "--resume=old",
                                 "--server=shared", "--disable-memory=false", "--no-server=false",
                                 "--settings", "--future"])
def test_pane_rejects_overrides(pane, arg):
    from dataclasses import replace
    from shantytown import agy_isolation

    root, card, binary, _ = pane
    override = replace(card, harness_options={"agy": {arg: True}})
    with pytest.raises(ValueError, match="without overrides"):
        with agy_isolation.interactive(root, override, binary=binary):
            pytest.fail("accepted conflicting arguments")


def test_pane_rejects_foreign_native_settings(pane):
    from shantytown import agy, agy_isolation

    root, card, binary, settings = pane
    agy.native_settings_path(settings).write_text('{"remoteAgent":"shared"}')
    with pytest.raises(ValueError, match="unexpected agy launch settings"):
        with agy_isolation.interactive(root, card, binary=binary):
            pytest.fail("accepted foreign settings")


def test_pane_rejects_replaced_kit(pane):
    from shantytown import agy_isolation

    root, card, binary, _ = pane
    (Path(card.workspace) / ".agents/hooks.json").write_text("{}")
    with pytest.raises(ValueError, match="changed provisioned"):
        with agy_isolation.interactive(root, card, binary=binary):
            pytest.fail("accepted replaced hooks")


def test_pane_executes_job_gate(pane):
    import shlex
    import subprocess
    from shantytown import agy_isolation

    root, card, binary, settings = pane
    with agy_isolation.interactive(root, card, binary=binary) as (_, ws, env):
        assert env["BOBBIN_ROLE"] == "worker"
        assert env["ST_ROLES"] == "worker,first"
        assert env["ST_REPORTS_TO"] == "boss"
        hooks = json.loads((ws / ".agents/hooks.json").read_text())
        command = shlex.split(hooks["shantytown"]["PreToolUse"][0]["hooks"][0]["command"])
        assert command[command.index("--settings") + 1] == str(settings)
        for method, expected in (("quipu_search", "allow"), ("quipu_write", "deny")):
            args = dict(ServerName="facts", ToolName=method, Arguments={})
            call = dict(name="call_mcp_tool", args=args)
            payload = dict(workspacePaths=[str(ws)], conversationId="fixture", toolCall=call)
            out = subprocess.check_output(command, cwd=ws, env=env, input=json.dumps(payload),
                                          text=True, timeout=15)
            assert json.loads(out)["decision"] == expected


@pytest.mark.parametrize("change", [
    {"role": "administrator"}, {"roles": ("worker", "administrator")},
    {"reports_to": "other"}, {"domain": "other"}, {"host": "other"},
])
def test_pane_refuses_identity_drift(pane, change):
    from dataclasses import replace
    from shantytown import agy_isolation

    root, card, binary, _ = pane
    with pytest.raises(ValueError, match="job identity"):
        with agy_isolation.interactive(root, replace(card, **change), binary=binary):
            pytest.fail("accepted substituted identity")


@pytest.mark.parametrize("change", ["standing", "missing", "remove_gate", "extra_hook", "profile"])
def test_pane_refuses_policy_drift(pane, change):
    from shantytown import agy, agy_isolation
    from shantytown.harness import get

    root, card, binary, settings = pane
    rec = eph.read(root, card.name)
    if change == "standing":
        program = get("agy")
        agent = root / "settings" / program.agent_settings_name(card.name)
        agent.parent.mkdir(parents=True)
        agent.write_text(program.render(program.settings(card.role, root)))
        body = agy.project_hooks(card.workspace, agent)
        rec["kit_files_sha256"][".agents/hooks.json"] = hashlib.sha256(body.encode()).hexdigest()
        eph.write(root, rec)
    elif change == "missing":
        settings.unlink()
    elif change == "profile":
        rec["jobspec"]["resolved"]["mcp_tools"]["facts"].append("quipu_write")
        eph.write(root, rec)
    else:
        data = json.loads(settings.read_bytes())
        gates = data["hooks"]["PreToolUse"]
        if change == "remove_gate":
            gates.pop()
        else:
            gates.append(gates[-1])
        settings.write_text(json.dumps(data, sort_keys=True, indent=2) + "\n")
    with pytest.raises(ValueError, match="projected agy hooks|job settings|profile hash"):
        with agy_isolation.interactive(root, card, binary=binary):
            pytest.fail("accepted substituted policy")


@pytest.mark.parametrize("drift", ["job", "settings", "native"])
def test_pane_rechecks_after_parser_probe(pane, monkeypatch, drift):
    from shantytown import agy, agy_isolation

    root, card, binary, settings = pane
    probe = agy_isolation.candidate_argv

    def change_after_probe(*args, **kwargs):
        argv = probe(*args, **kwargs)
        if drift == "job":
            record = eph.read(root, card.name)
            record["item"] = "other"
            eph.write(root, record)
        elif drift == "settings":
            settings.write_text('{"hooks":{}}')
        else:
            agy.native_settings_path(settings).write_text("{}")
        return argv

    monkeypatch.setattr(agy_isolation, "candidate_argv", change_after_probe)
    with pytest.raises(ValueError, match="binding changed|job settings|launch settings"):
        with agy_isolation.interactive(root, card, binary=binary):
            pytest.fail("accepted drift during qualification")
