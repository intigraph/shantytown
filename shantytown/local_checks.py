"""Host-configured local checks: `[[doctor.local_checks]]` in shantytown.toml.

A host runs small scheduled jobs of its own (a nightly publish, a backup) whose
only failure signal is a status command that exits non-zero. Nothing runs that
command by itself, so a job that fails for days stays silent. This module runs
each declared command and reports the failing ones in `st ops doctor` and
`st anchor`, the two surfaces someone already reads every session. It knows
nothing about any particular job: the command, its name and its hint all come
from the host's own root config.

Security, because a config row becomes a process:
  * the argv comes only from the root config and runs as the invoking user,
    never through a shell, with stdin closed;
  * its output is UNTRUSTED text: control and format characters are removed and
    the shown line is capped at OUTPUT_CAP characters, so a check cannot draw on
    the operator's terminal or flood the anchor;
  * every run is bounded by its timeout (at most TIMEOUT_MAX seconds) and the
    whole process group is killed when it runs out, so a grandchild cannot keep
    the doctor waiting.

THREE states, never two. A check the anchor's budget cut short is UNKNOWN: it
did not pass, and rendering "could not look" as "fine" is the exit-2 lie the
rest of st already refuses.
"""
from __future__ import annotations

import math
import os
import re
import signal
import subprocess
import tempfile
import time
import unicodedata
from dataclasses import dataclass

TIMEOUT_DEFAULT = 10
TIMEOUT_MAX = 60
# The anchor runs at every session start and must stay fast: all checks share
# this total, and one that runs out of it is UNKNOWN, never passing.
ANCHOR_BUDGET_S = 3.0
OUTPUT_CAP = 120
_READ_CAP = 4096
_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}")
_KEYS = {"name", "command", "timeout", "hint"}

PASS = "pass"
FAIL = "fail"
UNKNOWN = "unknown"


@dataclass(frozen=True)
class LocalCheck:
    name: str
    command: tuple[str, ...]
    timeout: float = TIMEOUT_DEFAULT
    hint: str = ""


@dataclass(frozen=True)
class Result:
    name: str
    state: str          # PASS | FAIL | UNKNOWN
    status: str         # "exit 1", "timed out after 10s", "command not found", ...
    line: str = ""      # first line of output, cleaned and capped
    hint: str = ""


def parse(tbl) -> tuple[LocalCheck, ...]:
    """The `[doctor]` table -> checks. Raises ValueError naming the bad key.

    A table that is absent yields no checks, so a host that never wrote one
    runs nothing and prints nothing.
    """
    if not isinstance(tbl, dict):
        raise ValueError(f"[doctor] must be a table, got {type(tbl).__name__}")
    unknown = sorted(set(tbl) - {"local_checks"})
    if unknown:
        raise ValueError(f"unknown key(s) in [doctor]: {', '.join(unknown)}; "
                         "expected one of: local_checks")
    rows = tbl.get("local_checks", [])
    if not isinstance(rows, list):
        raise ValueError("[[doctor.local_checks]] must be an array of tables")
    checks, seen = [], set()
    for n, row in enumerate(rows):
        where = f"doctor.local_checks[{n}]"
        if not isinstance(row, dict):
            raise ValueError(f"{where} must be a table")
        unknown = sorted(set(row) - _KEYS)
        if unknown:
            raise ValueError(f"unknown key(s) in [{where}]: {', '.join(unknown)}; "
                             f"expected one of: {', '.join(sorted(_KEYS))}")
        name = row.get("name")
        if not isinstance(name, str) or not _NAME.fullmatch(name):
            raise ValueError(f"{where}.name must be 1-64 characters of letters, digits, "
                             "'.', '_' or '-', starting with a letter or digit")
        if name in seen:
            raise ValueError(f"{where}.name {name!r} is declared twice")
        seen.add(name)
        command = row.get("command")
        # A string would mean a shell line; a list is the argv itself.
        if (not isinstance(command, list) or not command
                or any(not isinstance(arg, str) or "\0" in arg for arg in command)
                or not command[0]):
            raise ValueError(f"{where}.command must be a nonempty list of argument strings "
                             "(it runs without a shell)")
        timeout = row.get("timeout", TIMEOUT_DEFAULT)
        if (isinstance(timeout, bool) or not isinstance(timeout, (int, float))
                or not math.isfinite(timeout) or not 0 < timeout <= TIMEOUT_MAX):
            raise ValueError(f"{where}.timeout must be a number of seconds in (0, {TIMEOUT_MAX}]")
        hint = row.get("hint", "")
        if not isinstance(hint, str):
            raise ValueError(f"{where}.hint must be a string")
        checks.append(LocalCheck(name, tuple(command), float(timeout), hint))
    return tuple(checks)


def clean(text: str, cap: int = OUTPUT_CAP) -> str:
    """Untrusted text -> one printable line: control and format characters
    (escape sequences, bidi overrides) dropped, whitespace folded, capped."""
    kept = "".join(ch for ch in text.replace("\t", " ")
                   if unicodedata.category(ch)[0] != "C")
    kept = " ".join(kept.split())
    return kept if len(kept) <= cap else kept[:cap - 1] + "…"


def _first_line(raw: bytes) -> str:
    for line in raw.decode("utf-8", "replace").splitlines():
        if line.strip():
            return clean(line)
    return ""


def _kill_group(proc: subprocess.Popen) -> None:
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError):
        pass
    proc.wait()


def run_one(check: LocalCheck, *, limit: float | None = None) -> Result:
    """Run one check. `limit` is a caller's budget below the check's own
    timeout: running out of IT is UNKNOWN, running out of the check's own
    timeout is a FAIL."""
    allowed = check.timeout if limit is None else min(check.timeout, limit)
    if allowed <= 0:
        return Result(check.name, UNKNOWN, "not run: time budget spent", hint=check.hint)
    # Output goes to an anonymous file, not a pipe: a grandchild that keeps a
    # pipe open would hold the read past the timeout.
    with tempfile.TemporaryFile() as out:
        try:
            proc = subprocess.Popen(list(check.command), stdin=subprocess.DEVNULL,
                                    stdout=out, stderr=subprocess.STDOUT,
                                    start_new_session=True)
        except FileNotFoundError:
            return Result(check.name, FAIL, "command not found", hint=check.hint)
        except OSError as exc:
            return Result(check.name, FAIL, f"could not run ({type(exc).__name__})",
                          hint=check.hint)
        try:
            code = proc.wait(timeout=allowed)
        except subprocess.TimeoutExpired:
            _kill_group(proc)
            out.seek(0)
            line = _first_line(out.read(_READ_CAP))
            if allowed < check.timeout:
                return Result(check.name, UNKNOWN, "time budget spent before it finished",
                              line, check.hint)
            return Result(check.name, FAIL, f"timed out after {check.timeout:g}s",
                          line, check.hint)
        out.seek(0)
        line = _first_line(out.read(_READ_CAP))
    if code == 0:
        return Result(check.name, PASS, "exit 0", line, check.hint)
    status = f"killed by signal {-code}" if code < 0 else f"exit {code}"
    return Result(check.name, FAIL, status, line, check.hint)


def run_all(checks, *, budget: float | None = None,
            clock=time.monotonic) -> list[Result]:
    """Run every check in order. With a `budget`, all of them share it."""
    deadline = None if budget is None else clock() + budget
    return [run_one(c, limit=None if deadline is None else deadline - clock())
            for c in checks]


def _detail(r: Result) -> str:
    text = f"{r.name}: {r.status}"
    if r.line:
        text += f": {r.line}"
    if r.hint and r.state == FAIL:
        text += f" (hint: {clean(r.hint)})"
    return text


def render_doctor(results: list[Result]) -> str:
    """One row per failing or unknown check, then one count line."""
    lines = ["  LOCAL CHECKS"]
    for r in results:
        if r.state != PASS:
            lines.append(f"  {'!' if r.state == FAIL else '?'} {_detail(r)}")
    passing = sum(1 for r in results if r.state == PASS)
    lines.append(f"  ✓ {passing} of {len(results)} passing")
    return "\n".join(lines)


def doctor_exit(results: list[Result]) -> int:
    """0 clean, 1 a failing check, 2 a check that could not tell."""
    states = {r.state for r in results}
    return 2 if UNKNOWN in states else 1 if FAIL in states else 0


def anchor_lines(results: list[Result]) -> list[str]:
    """One line per check that did not pass; nothing when all pass."""
    out = []
    for r in results:
        if r.state == FAIL:
            out.append(f"LOCAL CHECK FAILING: {_detail(r)}")
        elif r.state == UNKNOWN:
            out.append(f"LOCAL CHECK UNKNOWN: {_detail(r)}")
    return out
