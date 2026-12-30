"""Isolated tool hooks for offline headless reviews, with no workspace imports."""
import hashlib
import json
from pathlib import Path
import sys

if __name__ == "__main__":
    # -I omits the script directory. Load only installed siblings, never cwd.
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    import agy_read_profile as profile
else:
    from . import agy_read_profile as profile


def unique(pairs):
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise ValueError("ambiguous JSON")
    return obj


def fingerprint(call, tools, workspace, kit_hash=None, fixture=None):
    path = Path(workspace) / ".agents/mcp_config.json"
    if path.resolve(strict=True) != path:
        raise ValueError("unexpected MCP kit path")
    raw = path.read_bytes()
    kit = json.loads(raw, object_pairs_hook=unique)
    servers = kit["mcpServers"]
    actual = hashlib.sha256(raw).hexdigest()
    args = call["args"]
    if (set(call) != {"id", "name", "args"} or call["name"] != "call_mcp_tool"
            or not isinstance(call["id"], str) or not call["id"].strip()
            or set(args) != {"ServerName", "ToolName", "Arguments"}
            or not isinstance(args["Arguments"], dict)
            or not isinstance(tools[args["ServerName"]], list)
            or args["ToolName"] not in tools[args["ServerName"]]):
        raise ValueError("unapproved MCP read")
    if fixture is None:
        if (actual != kit_hash or args["ToolName"] not in profile.QUIPU_READ_TOOLS
                or not servers[args["ServerName"]]["serverUrl"]):
            raise ValueError("unverified read policy")
    else:
        review = profile.ReviewedRead(scope=profile.Scope(**fixture["scope"]),
                                      server=fixture["server"], url=fixture["url"],
                                      tool=fixture["tool"])
        active = profile.Scope(**fixture["active"])
        url = servers[review.server]["serverUrl"]
        projected = {review.server: {"type": "http", "url": url}}
        if (active.workspace != Path(workspace).name
                or kit != {"mcpServers": {review.server: {"serverUrl": url}}}
                or not profile.matches(review, active, projected, call)):
            raise ValueError("unreviewed fixture read")
    # Bind arguments without retaining queries or response bodies in the log.
    return hashlib.sha256(json.dumps(
        [workspace, actual, fixture, call], sort_keys=True, allow_nan=False).encode()).hexdigest()


def pair(event, directory, identity, digest):
    # Reserve each ID once, even if a second Pre changes the arguments.
    # The empty directory survives Post until the private home is discarded.
    key = hashlib.sha256(json.dumps(identity).encode()).hexdigest()
    slot = directory / ("read-" + key)
    pending = slot / digest
    if event == "PreToolUse":
        slot.mkdir(mode=0o700)
        pending.touch(mode=0o600, exist_ok=False)
    elif event == "PostToolUse":
        pending.unlink()
    else:
        raise ValueError("invalid read event")


def successful(result):
    # Only the offline fixture's explicit MCP text result is qualified.
    if (not isinstance(result, dict) or set(result) != {"isError", "content"}
            or result["isError"] is not False or not isinstance(result["content"], list)):
        return False
    return bool(result["content"]) and all(
        isinstance(part, dict) and part.get("type") == "text"
        and isinstance(part.get("text"), str) and part["text"].strip()
        for part in result["content"])


if __name__ == "__main__":
    denied = Path(sys.argv[1])
    event = sys.argv[4]
    try:
        native = json.load(sys.stdin, object_pairs_hook=unique)
        policy = json.loads(sys.argv[3], object_pairs_hook=unique)
        digest = fingerprint(native["toolCall"], workspace=sys.argv[2], **policy)
        ok = (native["workspacePaths"] == [sys.argv[2]] and not native.get("error")
              and native.get("status", "SUCCESS") == "SUCCESS"
              and not native.get("denied_actions")
              and ((event == "PreToolUse" and "toolResult" not in native)
                   or (event == "PostToolUse" and successful(native.get("toolResult")))))
        if ok:
            pair(event, denied.parent, native["toolCall"]["id"], digest)
    except (KeyError, ValueError, TypeError, OSError, RecursionError):
        ok = False
    if ok:
        with denied.with_name("reads").open("a", encoding="ascii") as log:
            log.write(f"{event} {digest}\n")
    else:
        denied.touch()
    print(json.dumps({"decision": "allow" if ok else "deny"}))
