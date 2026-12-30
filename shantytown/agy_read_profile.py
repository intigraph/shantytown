"""Offline comparison of one isolated AGY read with an independent review.

Only synthetic hosts qualify. Before deployment a controller must authenticate
the running job and its workspace, verify review and kit provenance, and bind
the same call through native pre/post hooks. Each real endpoint must enforce
tenant isolation and reject writes independently, with observed denial tests.
No profile here provisions a server or grants launch authority.
"""
from dataclasses import dataclass
import re

QUIPU_READ_TOOLS = {"quipu_query", "quipu_ask", "quipu_search", "quipu_graph_list"}


@dataclass(frozen=True)
class Scope:
    workspace: str
    role: str
    job: str
    tenant: str


@dataclass(frozen=True)
class ReviewedRead:
    scope: Scope
    server: str
    url: str
    tool: str


def _name(value):
    return isinstance(value, str) and re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_.-]*", value)


def _arguments(server, tenant, arguments):
    if not isinstance(arguments, dict):
        return False
    if server == "bobbin":
        # An omitted repo would search every indexed repository.
        query = arguments.get("query")
        return (set(arguments) == {"repo", "query"} and arguments["repo"] == tenant
                and isinstance(query, str) and bool(query.strip()))
    path = arguments.get("file")
    return (set(arguments) == {"file"} and isinstance(path, str)
            and all(_name(part) for part in path.split("/")))


def matches(review: ReviewedRead, active: Scope, servers: dict, call: dict) -> bool:
    """Compare decoded, duplicate-free fixture data with one trusted binding.

    The fixture models one repository per tenant. Yupana has no tenant argument,
    so its dedicated endpoint must be pinned by review for this exact scope.
    """
    if (not isinstance(review, ReviewedRead) or not isinstance(active, Scope)
            or not all(_name(value) for value in (
                active.workspace, active.role, active.job, active.tenant))
            or review.scope != active):
        return False
    if (not isinstance(review.url, str)
            or not re.fullmatch(r"https://[a-z0-9-]+(?:\.[a-z0-9-]+)*\.invalid/mcp", review.url)
            or (review.server, review.tool) not in (
                ("bobbin", "search"), ("yupana", "yupana_symbols"))):
        return False
    # Exact equality excludes even empty header maps and alternate transports.
    if servers != {review.server: {"type": "http", "url": review.url}}:
        return False
    if (not isinstance(call, dict) or set(call) != {"id", "name", "args"}
            or call["name"] != "call_mcp_tool" or not _name(call["id"])):
        return False
    args = call["args"]
    return (isinstance(args, dict) and set(args) == {"ServerName", "ToolName", "Arguments"}
            and args["ServerName"] == review.server and args["ToolName"] == review.tool
            and _arguments(review.server, active.tenant, args["Arguments"]))
