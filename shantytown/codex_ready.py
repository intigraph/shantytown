"""Bounded readiness for the per-card Remote Control daemon before TUI attach.

`remote-control start --json` is idempotent and reports the live relay status.
A spawned daemon is not necessarily connected yet. In particular, two immediate
starts can both see the transient errored state and strand the pane at a shell.
"""
from __future__ import annotations

import argparse
import json
import os
import signal
import subprocess
import sys
import tempfile
import time

TIMEOUT = 20.0
INTERVAL = 0.5
ATTEMPT_TIMEOUT = 5.0
# A SIGKILLed child is normally reaped at once, but a loaded host has stalled
# that reap for seconds. An unbounded wait there would hold the TUI start past
# the readiness deadline, so the reap gets a small grace and then gives up.
REAP_TIMEOUT = 1.0


def _attempt(command: list[str], timeout: float) -> str:
    # Files avoid pipe inheritance keeping communicate() alive after its child
    # timed out. Never echo provider output: it can carry remote identity/auth.
    with tempfile.TemporaryFile() as output:
        try:
            proc = subprocess.Popen(command, stdin=subprocess.DEVNULL,
                                    stdout=output, stderr=subprocess.DEVNULL,
                                    start_new_session=True)
        except OSError:
            return "command unavailable"
        try:
            proc.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except (ProcessLookupError, PermissionError):
                # macOS answers EPERM, not ESRCH, when the child exited at the
                # timeout boundary and is still unreaped; the wait below reaps it.
                pass
            try:
                proc.wait(timeout=REAP_TIMEOUT)
            except subprocess.TimeoutExpired:
                return "command timed out (not reaped)"
            return "command timed out"
        output.seek(0)
        try:
            payload = json.loads(output.read(65537))
        except (ValueError, UnicodeError):
            return "invalid status response"
    if not isinstance(payload, dict):
        return "invalid status response"
    status = payload.get("status")
    if status not in ("disabled", "connecting", "connected", "errored"):
        return "unknown status"
    if proc.returncode != 0:
        return f"{status} (command failed)"
    if payload.get("timedOut") is not False:
        return f"{status} (readiness unconfirmed)"
    return status


def wait_ready(command: list[str], *, timeout: float = TIMEOUT,
               interval: float = INTERVAL, agent: str | None = None) -> bool:
    deadline = time.monotonic() + timeout
    last = "not checked"
    print("  waiting for Codex Remote Control to connect "
          f"(up to {timeout:g}s)", file=sys.stderr, flush=True)
    while (remaining := deadline - time.monotonic()) > 0:
        # The launcher's repair precedes pane replacement and the emitted
        # remote-control stop. Either can leave a stale startup lock AFTER that
        # check. Retry only the existing ownership-proven repair here, at the
        # actual start boundary; a timed-out start can leave the same residue.
        if agent:
            from . import codex_daemon
            try:
                fixed = codex_daemon.repair(agent)
            except OSError:
                print(f"  refused: cannot repair Codex daemon for {agent}; "
                      "TUI not started", file=sys.stderr, flush=True)
                return False
            if fixed.blocked:
                print(f"  repaired {codex_daemon.FLAG} for {agent}: "
                      f"{fixed.reason()}", file=sys.stderr, flush=True)
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        try:
            last = _attempt(command, min(ATTEMPT_TIMEOUT, remaining))
        except subprocess.TimeoutExpired:
            # A probe timeout is a not-ready answer, never a launcher crash: an
            # escaped TimeoutExpired strands the pane without the refusal text.
            last = "command timed out"
        if last == "connected":
            print("  Codex Remote Control connected; attaching TUI",
                  file=sys.stderr, flush=True)
            return True
        remaining = deadline - time.monotonic()
        if remaining > 0:
            time.sleep(min(interval, remaining))
    print(f"  refused: Codex Remote Control did not connect within {timeout:g}s "
          f"(last status: {last}); TUI not started. Inspect the per-card "
          "daemon/authentication with `st agent log <agent>`; after recovery "
          "use `st agent stop <agent>` then `st agent new <agent>`.",
          file=sys.stderr, flush=True)
    return False


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--agent", help="card whose proven stale daemon may be repaired")
    parser.add_argument("command", nargs=argparse.REMAINDER)
    args = parser.parse_args(argv)
    command = args.command
    if command[:1] == ["--"]:
        command = command[1:]
    if not command:
        parser.error("a daemon start command is required after --")
    return 0 if wait_ready(command, agent=args.agent) else 1


if __name__ == "__main__":
    raise SystemExit(main())
