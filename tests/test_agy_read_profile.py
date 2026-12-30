"""Synthetic controls for the unconnected read profile candidate."""
from dataclasses import replace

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
