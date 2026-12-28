"""Isolated PreToolUse command for headless reviews, with no workspace imports."""
import json
from pathlib import Path
import sys


def allowed(native, workspace, tools):
    call = native["toolCall"]
    args = call["args"]
    return (native["workspacePaths"] == [workspace] and call["name"] == "call_mcp_tool"
            and isinstance(args["Arguments"], dict)
            and args["ToolName"] in tools[args["ServerName"]])


if __name__ == "__main__":
    try:
        ok = allowed(json.load(sys.stdin), sys.argv[2], json.loads(sys.argv[3]))
    except (KeyError, ValueError, TypeError):
        ok = False
    if ok:
        with Path(sys.argv[1]).with_name("reads").open("ab") as log:
            log.write(b"1")
    else:
        Path(sys.argv[1]).touch()
    print(json.dumps({"decision": "allow" if ok else "deny"}))
