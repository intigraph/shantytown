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
with Path("inputs").open("a") as log:
    print(message["event"], file=log)
if case == "quota":
    sys.exit("AGY_ERROR RESOURCE_EXHAUSTED 429")
if case == "http":
    sys.exit("private detail\nHTTP 429 Too Many Requests: Bearer sentinel")
if case == "unrelated":
    sys.exit("AGY_ERROR RESOURCE_EXHAUSTED 4290")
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
    assert Path("inputs").read_text().splitlines() == ["user"]


@pytest.mark.parametrize("case", ["quota", "http"])
def test_throttled_after_input_never_replays_or_reports(review, case):
    run, root, rec, reports = review
    with pytest.raises(agy_headless.StreamThrottled) as error:
        run(case)
    assert str(error.value) == (
        "agy stream throttled after input (HTTP 429, exit 1): submission unknown, do not retry")
    assert Path("inputs").read_text().splitlines() == ["user"]
    assert reports == [] and eph.read(root, rec["name"])["result"] is None


def test_unrelated_exit_is_not_throttling(review):
    run, _, _, reports = review
    with pytest.raises(ValueError, match="^agy process failed$"):
        run("unrelated")
    assert reports == []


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
