"""Synthetic controls for the unconnected read profile candidate."""
from dataclasses import asdict, replace

import pytest

from shantytown import agy_read_profile as profile, job_tools


@pytest.fixture(params=["bobbin", "yupana"])
def case(request):
    server = request.param
    scope = profile.Scope("checkout", "reviewer", "job-1", "sample")
    url = f"https://{server}.sample.invalid/mcp"
    if server == "bobbin":
        tool, arguments = "search", {"repo": "sample", "query": "entry point"}
    else:
        tool, arguments = "yupana_symbols", {"file": "src/main.py"}
    review = profile.ReviewedRead(scope, server, url, tool)
    call = {"id": "read-1", "name": "call_mcp_tool", "args": {
        "ServerName": server, "ToolName": tool, "Arguments": arguments}}
    return review, scope, {server: {"url": url, "type": "http"}}, call


def test_candidate_only(case):
    review, _, servers, _ = case
    assert profile.matches(*case)
    spec = {"mcp_tools": {review.server: [review.tool]}}
    assert job_tools.anonymous_read_servers(servers, spec) == set()


def test_existing_quipu_control():
    servers = {"facts": {"url": "https://facts.invalid/mcp"}}
    spec = {"mcp_tools": {"facts": ["quipu_search"]}}
    assert job_tools.anonymous_read_servers(servers, spec) == {"facts"}


@pytest.mark.parametrize("field", ["workspace", "role", "job", "tenant"])
@pytest.mark.parametrize("value", [None, "", " ", "*", "different"])
def test_scope(case, field, value):
    review, scope, servers, call = case
    changed = replace(scope, **{field: value})
    assert not profile.matches(review, changed, servers, call)
    if value != "different":
        assert not profile.matches(replace(review, scope=changed), changed, servers, call)


@pytest.mark.parametrize("fields", [
    {"type": "unknown"}, {"type": "stdio"}, {"command": "fixture"},
    {"headers": {}}, {"http_headers": {"X-Tenant": "sample"}},
    {"headersHelper": "fixture"}, {"env": {}}, {"enabled_tools": ["write"]},
    {"url": "https://other.invalid/mcp"},
])
def test_transport(case, fields):
    review, _, servers, _ = case
    servers[review.server].update(fields)
    assert not profile.matches(*case)


@pytest.mark.parametrize("url", [
    "http://fixture.invalid/mcp", "https://fixture.example/mcp",
    "https://user@fixture.invalid/mcp", "https://fixture.invalid/mcp?tenant=other",
    "https://fixture.invalid/mcp#other", "https://$HOST.invalid/mcp",
])
def test_review_cannot_enable_real_or_dynamic_endpoint(case, url):
    review, scope, servers, call = case
    servers[review.server]["url"] = url
    assert not profile.matches(replace(review, url=url), scope, servers, call)


def test_missing_or_additional_authority(case):
    review, scope, servers, call = case
    assert not profile.matches(None, scope, servers, call)
    assert not profile.matches(review, None, servers, call)
    assert not profile.matches(review, scope, {}, call)
    assert not profile.matches(review, scope, servers | {"extra": {}}, call)
    del servers[review.server]["type"]
    assert not profile.matches(*case)


@pytest.mark.parametrize("tool", ["write", "search", "yupana_symbols", "*"])
def test_method_even_if_reviewed(case, tool):
    review, scope, servers, call = case
    if tool == review.tool:
        tool = "delete"
    call["args"]["ToolName"] = tool
    assert not profile.matches(*case)
    assert not profile.matches(replace(review, tool=tool), scope, servers, call)


@pytest.mark.parametrize("change", [
    {"ServerName": "other"}, {"headers": {}}, {"Arguments": None},
    {"Arguments": {"repo": "other", "query": "entry point"}},
    {"Arguments": {"query": "entry point"}},
    {"Arguments": {"file": "src/main.py", "tenant": "other"}},
    {"Arguments": {"file": "../other/main.py"}},
    {"Arguments": {"file": "/other/main.py"}},
])
def test_call_arguments(case, change):
    case[-1]["args"].update(change)
    assert not profile.matches(*case)


@pytest.mark.parametrize("change", [{"id": ""}, {"name": "shell"}, {"headers": {}}])
def test_call_envelope(case, change):
    case[-1].update(change)
    assert not profile.matches(*case)


@pytest.fixture(params=["pane", "headless"])
def route(request, case, tmp_path, monkeypatch):
    import json
    import shlex
    import subprocess
    from shantytown import agy_headless, agy_hooks

    review, active, _, call = case
    workspace = tmp_path / active.workspace
    (workspace / ".agents").mkdir(parents=True)
    monkeypatch.chdir(workspace)
    kit = workspace / ".agents/mcp_config.json"
    kit.write_text(json.dumps({"mcpServers": {review.server: {"serverUrl": review.url}}}))
    settings = tmp_path / "settings.json"
    settings.write_text('{"hooks":{}}')
    native = dict(workspacePaths=[str(workspace)], conversationId="session", toolCall=call)
    home = tmp_path / "home"

    def invoke(event="PreToolUse", **kwargs):
        if event == "PostToolUse":
            native["toolResult"] = dict(isError=False, content=[dict(type="text", text="ok")])
        if request.param == "pane":
            result = agy_hooks.dispatch(event, native, settings, **kwargs)
            return result.get("decision", "allow")
        path = home / ".gemini/config/hooks.json"
        if not path.exists():
            agy_headless._guard(home, {review.server: [review.tool]}, **kwargs)
        command = json.loads(path.read_text())["review"][event][0]["hooks"][0]["command"]
        return json.loads(subprocess.check_output(
            shlex.split(command), input=json.dumps(native), text=True, timeout=10))["decision"]
    return invoke, kit


def test_wrong_scope_denied(case, route):
    review, active, servers, call = case
    if review.server == "bobbin":
        call["args"]["Arguments"]["repo"] = "other"
    else:
        active = replace(active, tenant="other")
    assert not profile.matches(review, active, servers, call)
    assert route[0](fixture=dict(asdict(review), active=asdict(active))) == "deny"


def test_no_review_denied(route, monkeypatch):
    # The isolated launcher marks its pane; an unmarked one keeps its own gate.
    monkeypatch.setenv("AGY_ISOLATED_PANE", "1")
    assert route[0]() == "deny"


@pytest.mark.parametrize("change", ["none", "arguments", "endpoint", "id", "no-pre", "before", "repeat"])
def test_review_pair(case, route, change):
    review, active, _, call = case
    invoke, kit = route
    policy = dict(asdict(review), active=asdict(active))
    if change == "before":
        kit.write_text(kit.read_text().replace("sample.invalid", "other.invalid"))
        assert invoke(fixture=policy) == "deny"
        return
    if change != "no-pre":
        assert invoke(fixture=policy) == "allow"
    if change in ("arguments", "repeat"):
        args = call["args"]["Arguments"]
        args["query" if review.server == "bobbin" else "file"] = "other"
    if change == "repeat":
        assert invoke(fixture=policy) == "deny"
    if change == "endpoint":
        kit.write_text(kit.read_text().replace("sample.invalid", "other.invalid"))
    if change == "id":
        call["id"] = "other"
    assert invoke("PostToolUse", fixture=policy) == ("allow" if change == "none" else "deny")
    if change == "none":
        assert invoke("PostToolUse", fixture=policy) == "deny"
