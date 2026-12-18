"""Carry Bobbin memory evidence on crew SessionStart, including fresh launches."""
import json
import os
import subprocess
import tempfile


def read_pins():
    server = os.environ.get("QUIPU_SERVER", "").strip()
    if not server:
        return "Bobbin memory UNKNOWN: QUIPU_SERVER is missing."
    if not os.environ.get("SHANTY_AGENT", "").strip():
        return "Bobbin memory UNKNOWN: crew identity is missing."
    # Bobbin 0.38 exposes its memory renderer only through compact. Omit the
    # session ID so reading pins never clears the real session's reducing ledger.
    # An empty working directory keeps Git and breadcrumb context out of this
    # hook, including when memory lookup returns no rows.
    try:
        with tempfile.TemporaryDirectory() as scratch:
            result = subprocess.run(
                ["bobbin", "hook", "session-context", "--budget", "15"],
                cwd=scratch, input=json.dumps({"source": "compact", "cwd": scratch}),
                env=dict(os.environ, BOBBIN_QUIPU_REMOTE=server),
                capture_output=True, text=True, timeout=3, check=True)
        reply = json.loads(result.stdout)["hookSpecificOutput"]
        text = reply["additionalContext"]
        if (reply["hookEventName"] == "SessionStart" and isinstance(text, str)
                and text.startswith("memory anchor (")):
            lines = text.splitlines()[:15]
            pins = [line for line in lines[1:] if line.startswith((
                "- Handoff: ", "- Directive: ", "- More memory pins omitted",
                "- Handoff unavailable", "- Directives unavailable"))]
            if any(line.startswith(("- Handoff", "- Directive")) for line in pins):
                return "\n".join([lines[0], *pins])
    except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError):
        pass
    return "Bobbin memory UNKNOWN: no verifiable handoff or directive output."


def main():
    if os.environ.get("BOBBIN_MEMORY_RECALL") == "0":
        return
    print(json.dumps({"hookSpecificOutput": {
        "hookEventName": "SessionStart", "additionalContext": read_pins()}}))


if __name__ == "__main__":
    main()
