"""Shared tool caches go when free disk nears the job floor.

2026-12-25 a Mac stood at 27 GiB free against a 25 GiB floor while its worktrees held
only 12 GiB: the space sat in the Go build cache (3.5 GiB), uv's cache (10.4 GiB) and
the temp folders that test runs leave behind (2.1 GiB). No job owns those, so neither
the job-end cleanup nor the reap sweep removed them, and at the floor the whole pool
queues.

`[ephemeral] tool_cache_margin_gb` (0 = off) runs, below disk_floor_gb + margin, only
steps whose output each tool rebuilds or downloads again:

- `go clean -cache`, skipped while `go build`, `go test` or `go run` is live;
- `uv cache prune` (never `uv cache clean`), skipped while `uv run` or `uv sync` is live;
- folders under `pytest-of-<user>` in the user's temp root, skipped while pytest is live;
- `dp-integration-*` folders there, skipped while a Go test is live.

A temp folder goes only when nothing in it changed in the last hour. A live-process
check without an answer counts as live, so the step is skipped. Every step logs its
path and size first, and the free space after it. Nothing else is touched.
"""
from __future__ import annotations

import getpass
import os
from pathlib import Path
import shutil
import subprocess
import sys
import time

from . import disk

#: A temp folder changed within this long may belong to a run that is still going.
MIN_AGE_S = 3600
#: Job ends come in bursts; one pass in this window is enough.
INTERVAL_S = 30 * 60
TOOL_TIMEOUT_S = 600
LIVE, NONE, UNKNOWN = "live", "none", "unknown"

GO_BUILD = r"(^|/)go (build|test|run)( |$)"
UV_RUN = r"(^|/)uv (run|sync)( |$)"
PYTEST = r"pytest"
# The desire-path integration test is a Go test: `go test` or its compiled binary.
GO_TEST = r"(^|/)go (test|run)( |$)|\.test( |$)"


def live(pattern: str, *, run=subprocess.run) -> str:
    """Whether a process whose command line matches the pattern runs now."""
    try:
        done = run(["pgrep", "-f", pattern], capture_output=True, text=True, timeout=30)
    except (OSError, subprocess.SubprocessError):
        return UNKNOWN
    # pgrep: 0 = a match, 1 = no match, anything else = it could not tell.
    return {0: LIVE, 1: NONE}.get(done.returncode, UNKNOWN)


def size(path: Path, *, run=subprocess.run) -> int | None:
    """Allocated bytes under path, like du; None when unreadable."""
    try:
        done = run(["du", "-sk", str(path)], capture_output=True, text=True, timeout=TOOL_TIMEOUT_S)
        return int(done.stdout.split()[0]) * 1024
    except (OSError, subprocess.SubprocessError, IndexError, ValueError):
        return None


def newest_mtime(path: Path) -> float:
    """The latest change anywhere in the tree; a symlink counts as itself."""
    best = path.lstat().st_mtime
    for top, dirs, files in os.walk(path, followlinks=False):
        for name in dirs + files:
            try:
                best = max(best, os.lstat(os.path.join(top, name)).st_mtime)
            except OSError:
                pass
    return best


def temp_root(*, run=subprocess.run, platform=sys.platform) -> Path | None:
    """The user's temp root that tests write to. Not $TMPDIR: st's own may be a job's."""
    if platform == "darwin":
        try:
            done = run(["getconf", "DARWIN_USER_TEMP_DIR"], capture_output=True, text=True,
                       timeout=30)
        except (OSError, subprocess.SubprocessError):
            return None
        value = done.stdout.strip()
        return Path(value) if done.returncode == 0 and value else None
    return Path("/tmp")


def _gib(n) -> str:
    return "?" if n is None else f"{n / disk.GB:.2f} GiB"


class Pass:
    """One pass over the steps; each line it logs is also kept in `lines`."""

    def __init__(self, watched: Path, *, run, usage, log, now):
        self.watched, self.run, self.usage, self.now = watched, run, usage, now
        self.lines: list[str] = []
        self._log = log

    def log(self, line: str) -> None:
        self.lines.append(line)
        self._log(line)

    def free(self) -> str:
        try:
            return f"{self.usage(self.watched).free / disk.GB:.1f} GiB free"
        except OSError as error:
            return f"free UNKNOWN ({type(error).__name__})"

    def held(self, step: str, pattern: str, what: str) -> bool:
        state = live(pattern, run=self.run)
        if state == NONE:
            return False
        reason = f"{what} is live" if state == LIVE else f"cannot tell whether {what} is live"
        self.log(f"{step}: skipped, {reason}")
        return True

    def tool(self, step: str, binary: str, where: list[str], action: list[str],
             pattern: str, what: str) -> None:
        exe = shutil.which(binary)
        if not exe:
            self.log(f"{step}: skipped, {binary} not installed")
            return
        if self.held(step, pattern, what):
            return
        try:
            found = self.run([exe, *where], capture_output=True, text=True, timeout=60)
        except (OSError, subprocess.SubprocessError) as error:
            self.log(f"{step}: skipped, cache path UNKNOWN ({type(error).__name__})")
            return
        path = found.stdout.strip()
        if found.returncode != 0 or not path or not Path(path).is_dir():
            self.log(f"{step}: skipped, no cache directory")
            return
        self.log(f"{step}: {path} {_gib(size(Path(path), run=self.run))} before {' '.join(action)}")
        try:
            done = self.run([exe, *action], capture_output=True, text=True, timeout=TOOL_TIMEOUT_S)
            outcome = "done" if done.returncode == 0 else f"exit {done.returncode}"
        except (OSError, subprocess.SubprocessError) as error:
            outcome = f"failed ({type(error).__name__})"
        self.log(f"{step}: {outcome}; {self.free()}")

    def temp(self, step: str, folders: list[Path], pattern: str, what: str) -> None:
        if not folders:
            return
        if self.held(step, pattern, what):
            return
        removed = 0
        for folder in folders:
            try:
                if folder.is_symlink() or not folder.is_dir():
                    continue
                if self.now - newest_mtime(folder) < MIN_AGE_S:
                    continue
            except OSError:
                continue
            self.log(f"{step}: {folder} {_gib(size(folder, run=self.run))} before removal")
            shutil.rmtree(folder, ignore_errors=True)
            removed += 1
        if removed:
            self.log(f"{step}: removed {removed} folder(s); {self.free()}")


def due(policy, watched: Path, *, usage=shutil.disk_usage) -> bool:
    margin = int(getattr(policy, "tool_cache_margin_gb", 0) or 0)
    if margin <= 0:
        return False
    floor = int(getattr(policy, "disk_floor_gb", 0) or 0)
    return usage(watched).free < (floor + margin) * disk.GB


def sweep(st_root, policy, *, run=subprocess.run, usage=shutil.disk_usage, log=None,
          now=None, user=None, tmp=None, platform=sys.platform) -> list[str]:
    """One pass when free space is under floor + margin; the lines it logged.

    Callers are the job end and the reap sweep. Neither may fail on it."""
    log = log or (lambda line: print(f"  tool caches: {line}", file=sys.stderr))
    now = time.time() if now is None else now
    watched, blind = disk.watched_path(policy, st_root)
    if blind:
        return []
    try:
        if not due(policy, watched, usage=usage):
            return []
    except OSError:
        return []
    stamp = Path(st_root) / "storage" / "tool-caches-at"
    try:
        if now - float(stamp.read_text()) < INTERVAL_S:
            return []
    except (OSError, ValueError):
        pass
    stamp.parent.mkdir(parents=True, exist_ok=True)
    stamp.write_text(str(now))
    p = Pass(Path(watched), run=run, usage=usage, log=log, now=now)
    p.log(f"below floor + margin on {watched}: {p.free()}")
    p.tool("go", "go", ["env", "GOCACHE"], ["clean", "-cache"], GO_BUILD,
           "go build, go test or go run")
    p.tool("uv", "uv", ["cache", "dir"], ["cache", "prune"], UV_RUN, "uv run or uv sync")
    root = Path(tmp) if tmp is not None else temp_root(run=run, platform=platform)
    if root is None:
        p.log("temp: skipped, temp root UNKNOWN")
        return p.lines
    user = user or getpass.getuser()
    pytest_dir = root / f"pytest-of-{user}"
    try:
        runs = sorted(c for c in pytest_dir.iterdir() if c.name.startswith("pytest-"))
    except OSError:
        runs = []
    p.temp("pytest temp", runs, PYTEST, "pytest")
    p.temp("dp test temp", sorted(root.glob("dp-integration-*")), GO_TEST, "a Go test")
    return p.lines
