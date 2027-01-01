"""Isolated tool hooks for offline headless reviews, with no workspace imports."""
import hashlib
import json
from pathlib import Path
import sys


def unique(pairs):
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise ValueError("ambiguous JSON")
    return obj


def fingerprint(call, tools):
    args = call["args"]
    if (set(call) != {"id", "name", "args"} or call["name"] != "call_mcp_tool"
            or not isinstance(call["id"], str) or not call["id"].strip()
            or set(args) != {"ServerName", "ToolName", "Arguments"}
            or not isinstance(args["Arguments"], dict)
            or args["ToolName"] not in tools[args["ServerName"]]):
        raise ValueError("unapproved MCP read")
    # Bind arguments without retaining queries or response bodies in the log.
    return hashlib.sha256(json.dumps(call, sort_keys=True, allow_nan=False).encode()).hexdigest()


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
        digest = fingerprint(native["toolCall"], json.loads(sys.argv[3]))
        ok = (native["workspacePaths"] == [sys.argv[2]] and not native.get("error")
              and native.get("status", "SUCCESS") == "SUCCESS"
              and not native.get("denied_actions")
              and ((event == "PreToolUse" and "toolResult" not in native)
                   or (event == "PostToolUse" and successful(native.get("toolResult")))))
    except (KeyError, ValueError, TypeError):
        ok = False
    if ok:
        with denied.with_name("reads").open("a", encoding="ascii") as log:
            log.write(f"{event} {digest}\n")
    else:
        denied.touch()
    print(json.dumps({"decision": "allow" if ok else "deny"}))
