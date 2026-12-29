"""Present each Codex patch target to the existing per-file edit guard."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import subprocess
import sys
import time

from .runtime import PRE_EDIT_PER_CALL_SECS, PRE_EDIT_TOTAL_BUDGET_SECS

MAX_WORKERS = 4


def targets(payload):
    if not isinstance(payload, dict) or payload.get("tool_name") != "apply_patch":
        return
    args = payload.get("tool_input")
    if not isinstance(args, dict):
        return
    patch = args.get("command", args.get("input"))
    if not isinstance(patch, str):
        return
    seen = set()
    # splitlines() also treats form feeds and Unicode separators in patch
    # content as boundaries, which can turn added text into a file header.
    for line in patch.split("\n"):
        line = line.removesuffix("\r")
        header, sep, name = line.partition(": ")
        if not sep or header not in ("*** Add File", "*** Update File", "*** Delete File",
                                     "*** Move to") or not name.strip():
            continue
        path = Path(payload.get("cwd") or Path.cwd()) / name.strip()
        if path not in seen:
            seen.add(path)
            yield {**payload, "tool_name": "Write" if header == "*** Add File" else "Edit",
                   "tool_input": {"file_path": str(path)}}


def main():
    # Share one total budget across the patch. A child failure must neither
    # manufacture a refusal from partial stdout nor override a later denial.
    deadline = time.monotonic() + PRE_EDIT_TOTAL_BUDGET_SECS
    payload = json.load(sys.stdin)
    # Own the child directly so a timeout cannot orphan a shell's subprocess.
    env = dict(os.environ, YUPANA_PROJECTION_HTTP_TIMEOUT_SECS=str(PRE_EDIT_PER_CALL_SECS),
               YUPANA_PROJECTION_TOTAL_BUDGET_SECS=str(PRE_EDIT_TOTAL_BUDGET_SECS))

    # Patch order must not decide which guards get the earliest cutoff.
    edits = sorted(targets(payload), key=lambda edit: edit["tool_input"]["file_path"])
    if not edits:
        return
    # Reserve one share for each queued group of four. A free worker can
    # start the next group early and use the time its predecessor saved.
    # Slow guards can still time out at their group's cutoff.
    groups = (len(edits) + MAX_WORKERS - 1) // MAX_WORKERS
    share = max(0, deadline - time.monotonic()) / groups

    def check(index):
        edit = edits[index]
        reserved = (groups - 1 - index // MAX_WORKERS) * share
        timeout = deadline - reserved - time.monotonic()
        if timeout <= 0:
            return None
        try:
            result = subprocess.run(
                ["yupana", "hook", "pre-edit"], env=env, input=json.dumps(edit),
                stdout=subprocess.PIPE, text=True, timeout=timeout, check=False)
            if result.returncode or not result.stdout.strip():
                return None
            answer = json.loads(result.stdout)
        except (OSError, ValueError, subprocess.TimeoutExpired):
            return None
        specific = answer.get("hookSpecificOutput") if isinstance(answer, dict) else None
        if isinstance(specific, dict) and specific.get("permissionDecision") == "deny":
            return result.stdout
        return None

    with ThreadPoolExecutor(max_workers=MAX_WORKERS) as pool:
        for denial in pool.map(check, range(len(edits))):
            if denial:
                print(denial, end="")
                return


if __name__ == "__main__":
    main()
